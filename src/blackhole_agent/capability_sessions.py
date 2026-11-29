"""Durable, interactive goal sessions for the invocation service.

``POST /sessions`` chooses the shortest available plan among those needing the
fewest external inputs. An awaiting session names each missing key and its
first consumer. Supplying the keys to ``/sessions/{id}/input`` starts execution.
Transitions are saved under ``artifacts/capability-service-sessions/`` and
streamed on ``/sessions/{id}/events``. Servers sharing a root serialize edits
per session. The executing worker holds an OS lock until its final checkpoint.
After owner loss, explicit resume also recovers a successful step whose
result was saved before its session checkpoint. Workers
support process-tree cancellation, bounded reproof of quarantined steps, and
signed terminal notifications. The final plan digest matches a one-shot solve of the same steps.
"""

from __future__ import annotations

import heapq
import json
import queue
import re
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from blackhole_agent.capability_compounder import atomic_write_json, utc_now_iso
from blackhole_agent.capability_service import (
    SOLVE_MAX_HEALED,
    SOLVE_MAX_STEPS,
    InvocationError,
    _digest,
    heal_quarantined_blockers,
    invoke_capability,
    load_invocable_capabilities,
)
from blackhole_agent.durable_state import durable_read_path, durable_write_path
from blackhole_agent.file_guard import atomic_write_json as write_step_receipt
from blackhole_agent.file_guard import file_guard, try_file_guard
from blackhole_agent.process_capture import ProcessCancelled
from blackhole_agent.session_notify import (
    MAX_NOTIFY_ATTEMPTS,
    RETRY_DELAYS_SECONDS,
    NotifyTargetError,
    normalize_notify_spec,
    post_session_notify,
    public_session_record,
    should_retry_notify,
)
from blackhole_agent.session_outbox import CallbackOutbox

SESSION_SCHEMA_VERSION = 1
SESSIONS_DIR_NAME = "capability-service-sessions"
# Per-request limits on distinct external inputs and expanded planner states.
MAX_ELICITED_KEYS = 4
MAX_PLANNER_EXPANSIONS = 20000

TERMINAL_STATUSES = frozenset({"solved", "unsolvable", "cancelled", "failed"})


def _notify_at(record: Mapping[str, Any]) -> float | None:
    """Legacy receipts also contain enough information to recognize a final response or exhausted budget."""
    if record["status"] not in TERMINAL_STATUSES or not record.get("notify_url") or not record.get("notify_secret"):
        return None
    receipt = record.get("notify") or {}
    if receipt.get("delivered") or int(receipt.get("attempts") or 0) >= MAX_NOTIFY_ATTEMPTS:
        return None
    status = receipt.get("last_status")
    if status is not None and not should_retry_notify(status, receipt.get("last_error") or ""):
        return None
    return receipt.get("next_attempt_at") or 0.0


def sessions_dir(root: Path) -> Path:
    return Path(root).resolve() / "artifacts" / SESSIONS_DIR_NAME


def _session_path(root: Path, session_id: str) -> Path:
    if (
        not isinstance(session_id, str)
        or session_id in {".", ".."}
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session_id)
    ):
        raise InvocationError(404, f"unknown session: {session_id!r}")
    return sessions_dir(root) / f"{session_id}.json"


class _CancelRequest:
    def __init__(self, record_path: Path):
        self.path = record_path.with_suffix(".cancel")

    def is_set(self) -> bool:
        return self.path.is_file()


def external_state_keys(invocable: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Requires keys no invocable capability provides — only a client can supply them."""

    provided: set[str] = set()
    required: set[str] = set()
    for item in invocable.values():
        provided |= set(item["provides"])
        required |= set(item["requires"])
    return required - provided


def plan_goal_with_elicitation(
    invocable: Mapping[str, Mapping[str, Any]],
    initial_keys: set[str],
    goal_keys: Sequence[str],
    *,
    max_steps: int = SOLVE_MAX_STEPS,
    max_elicited: int = MAX_ELICITED_KEYS,
) -> dict[str, Any] | None:
    """Work backward from the goal, minimizing distinct user inputs, then steps.

    Prepending a tool replaces its outputs with its prerequisites. An external
    requirement can never disappear, so its count is a lower bound on every
    extension. The first complete plan popped from the heap has minimum cost.
    """
    external = external_state_keys(invocable)
    producers: dict[str, list[str]] = {}
    for name, item in invocable.items():
        for key in item["provides"]:
            producers.setdefault(key, []).append(name)
    goal = frozenset(goal_keys) - initial_keys
    initial_inputs = len(goal & external)
    if initial_inputs > max_elicited or goal.difference(external, producers):
        return None

    # A suffix is stored in execution order to break equal-cost ties consistently.
    frontier: list[tuple[int, int, tuple[str, ...], frozenset[str]]] = [(initial_inputs, 0, (), goal)]
    best: dict[frozenset[str], tuple[int, tuple[str, ...]]] = {goal: (0, ())}
    expansions = 0
    while frontier:
        _, depth, program, needed = heapq.heappop(frontier)
        if (depth, program) != best[needed]:
            continue
        if needed <= external:
            consumers: dict[str, str] = {}
            for name in program:
                for key in invocable[name]["requires"]:
                    if key in needed:
                        consumers.setdefault(key, name)
            for key in sorted(needed):
                consumers.setdefault(key, "goal")
            return {"program": list(program), "elicited_keys": sorted(needed), "key_consumers": consumers}
        if depth >= max_steps:
            continue
        if expansions >= MAX_PLANNER_EXPANSIONS:
            break
        expansions += 1
        candidates = {producer for key in needed for producer in producers.get(key, ())}
        for name in candidates:
            item = invocable[name]
            before = needed.difference(item["provides"]).union(item["requires"]) - initial_keys
            inputs_needed = len(before & external)
            if before >= needed or inputs_needed > max_elicited:
                continue
            # Suffixes with identical prerequisites admit exactly the same prefixes.
            rank = (depth + 1, (name,) + program)
            if before in best and best[before] <= rank:
                continue
            best[before] = rank
            heapq.heappush(frontier, (inputs_needed, *rank, before))
    return None


def _compute_session_digest(record: Mapping[str, Any]) -> str:
    return _digest(
        {
            "session_id": record["session_id"],
            "goal": record["goal"],
            "initial_state": record["initial_state"],
            "status": record["status"],
            "plan": record["plan"],
            "outcome": record["outcome"],
            "transitions": [
                {
                    "seq": transition["seq"],
                    "kind": transition["kind"],
                    "detail": transition.get("detail"),
                }
                for transition in record["transitions"]
            ],
        }
    )


def session_event_offset(record: Mapping[str, Any], cursor: str) -> int:
    """Locate the last acknowledged transition in this session's saved history."""

    if not cursor:
        return -1
    owner, _, number = cursor.rpartition(":")
    if not owner or not re.fullmatch(r"0|[1-9][0-9]{0,18}", number):
        raise InvocationError(400, "invalid_session_event_id")
    offset = int(number)
    if owner != record["session_id"] or offset >= len(record["transitions"]):
        raise InvocationError(409, "session_event_id_not_in_history")
    return offset


def session_event_payload(record: Mapping[str, Any], after: int = -1) -> dict[str, Any]:
    """Current public snapshot and the consecutive transitions leading up to it."""

    transitions = record.get("transitions") or []
    return {
        "session_id": record.get("session_id"),
        "status": record.get("status"),
        "goal": record.get("goal"),
        "pending_keys": list(record.get("pending_keys") or []),
        "key_consumers": dict(record.get("key_consumers") or {}),
        "elicited_keys": list(record.get("elicited_keys") or []),
        "plan": record.get("plan"),
        "outcome": record.get("outcome"),
        "error": record.get("error"),
        "session_digest": record.get("session_digest"),
        "transition": transitions[-1] if transitions else None,
        "transitions": transitions[after + 1:],
    }


def _plan_digest(record: Mapping[str, Any]) -> str:
    return _digest(
        {
            "initial_state": record["initial_state"],
            "goal": record["goal"],
            "plan": record["plan"],
            "steps": [
                {"capability_id": step["capability_id"], "response_digest": step["response_digest"]}
                for step in record["steps"]
            ],
            "outcome": record["outcome"],
        }
    )


class SessionManager:
    """Owns session records, execution threads, and cancel events."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._listeners_lock = threading.Lock()
        self._event_listeners: dict[str, list[queue.Queue]] = {}
        self.outbox = CallbackOutbox(durable_write_path(sessions_dir(self.root)), self._deliver_notify)

    # -- persistence ------------------------------------------------------

    def _load(self, session_id: str) -> dict[str, Any]:
        path = durable_read_path(_session_path(self.root, session_id))
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise InvocationError(404, f"unknown session: {session_id}") from exc
        if not isinstance(record, dict) or record.get("schema_version") != SESSION_SCHEMA_VERSION:
            raise InvocationError(409, f"session {session_id} has an unsupported schema")
        if record.get("session_id") != session_id or not record.get("status"):
            raise InvocationError(409, f"session {session_id} has an invalid record")
        record.setdefault("healing", [])
        return record

    def _persist(self, record: dict[str, Any], *, notify: bool = True) -> dict[str, Any]:
        record["updated_at"] = utc_now_iso()
        record["session_digest"] = _compute_session_digest(record)
        pending = notify and _notify_at(record) is not None
        if pending:
            # The caller holds the record lock. A surviving sender can discover this checkpoint even
            # if the process exits immediately after replacing the JSON.
            self.outbox.mark(record["session_id"])
        atomic_write_json(_session_path(self.root, record["session_id"]), record)
        with self._listeners_lock:
            listeners = tuple(self._event_listeners.get(record["session_id"], ()))
        if listeners:
            event = session_event_payload(record)
            for listener in listeners:
                try:
                    listener.put_nowait(event)
                except queue.Full:
                    pass  # A durable reader already has a wakeup pending.
        if pending:
            self.outbox.wake()
        return record

    def subscribe_events(self, session_id: str, *, coalesce: bool = False) -> queue.Queue:
        """Enqueue the current snapshot, then publish local updates to this reader."""
        listener: queue.Queue = queue.Queue(maxsize=1 if coalesce else 0)
        with self._edit(session_id) as record, self._listeners_lock:
            listener.put_nowait(session_event_payload(record))
            self._event_listeners.setdefault(session_id, []).append(listener)
        return listener

    def unsubscribe_events(self, session_id: str, listener: queue.Queue) -> None:
        with self._listeners_lock:
            listeners = self._event_listeners.get(session_id)
            if listeners and listener in listeners:
                listeners.remove(listener)
                if not listeners:
                    del self._event_listeners[session_id]

    def _transition(self, record: dict[str, Any], kind: str, detail: Any = None) -> None:
        record["transitions"].append(
            {
                "seq": len(record["transitions"]),
                "kind": kind,
                "at": utc_now_iso(),
                "detail": detail,
            }
        )

    # -- planning ---------------------------------------------------------

    def _plan_with_healing(
        self, record: dict[str, Any], state_keys: set[str]
    ) -> dict[str, Any] | None:
        """Re-prove quarantined steps only if they unlock a plan or save a user input."""

        invocable = load_invocable_capabilities(self.root)
        healthy = {cid: item for cid, item in invocable.items() if not item.get("quarantine")}
        planned = plan_goal_with_elicitation(healthy, state_keys, record["goal"])
        if len(healthy) == len(invocable) or (planned is not None and not planned["elicited_keys"]):
            return planned
        blocked = plan_goal_with_elicitation(invocable, state_keys, record["goal"])
        if blocked is None or (planned is not None and len(blocked["elicited_keys"]) >= len(planned["elicited_keys"])):
            return planned
        attempted = {entry["capability_id"] for entry in record["healing"]}
        entries = heal_quarantined_blockers(
            self.root, invocable, blocked["program"], attempted=attempted
        )
        if entries:
            record["healing"].extend(entries)
            self._transition(record, "healed", {"healing": entries})
        if not any(entry["reinstated"] for entry in entries):
            return planned
        invocable = load_invocable_capabilities(self.root)
        healthy = {cid: item for cid, item in invocable.items() if not item.get("quarantine")}
        healed_plan = plan_goal_with_elicitation(healthy, state_keys, record["goal"])
        if healed_plan is not None and (
            planned is None or len(healed_plan["elicited_keys"]) < len(planned["elicited_keys"])
        ):
            return healed_plan
        return planned

    # -- recovery ---------------------------------------------------------

    @contextmanager
    def _edit(self, session_id: str, recovered: list[str] | None = None) -> Iterator[dict[str, Any]]:
        source = _session_path(self.root, session_id)
        if not durable_read_path(source).is_file():
            raise InvocationError(404, f"unknown session: {session_id}")
        path = durable_write_path(source)
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_guard(path):
            record = self._load(session_id)
            if record.get("status") == "running":
                lease = try_file_guard(path.with_suffix(".worker"))
                if lease is not None:
                    with lease:
                        cancel = _CancelRequest(path)
                        detail = "execution owner exited"
                        if cancel.is_set():
                            detail += " before confirming cancellation"
                        record["status"] = "interrupted"
                        self._transition(record, "interrupted", detail)
                        self._persist(record)
                        if recovered is not None:
                            recovered.append(session_id)
            yield record

    def _current(self, session_id: str, recovered: list[str] | None = None) -> dict[str, Any]:
        # A Windows reader can collide with a checkpoint's atomic replacement.
        with self._edit(session_id, recovered) as record:
            return record

    def _records(self, recovered: list[str] | None = None) -> Iterator[dict[str, Any]]:
        directory = sessions_dir(self.root)
        ids = {p.stem for folder in {directory, durable_read_path(directory)} for p in folder.glob("*.json")}
        for session_id in sorted(ids):
            try:
                yield self._current(session_id, recovered)
            except (InvocationError, OSError, ValueError):
                continue

    def recover(self) -> list[str]:
        """Reconcile abandoned workers and retry pending terminal notifications."""
        recovered: list[str] = []
        pending = False
        for record in self._records(recovered):
            if _notify_at(record) is not None:
                self.outbox.mark(record["session_id"])
                pending = True
        if pending:
            self.outbox.wake()
        return recovered

    # -- API --------------------------------------------------------------

    def list_sessions(self) -> dict[str, Any]:
        fields = ("session_id", "status", "goal", "session_digest")
        items = [{key: record.get(key) for key in fields} for record in self._records()]
        return {"ok": True, "sessions": items, "count": len(items)}

    def get_session(self, session_id: str) -> dict[str, Any]:
        record = self._current(session_id)
        return {"ok": True, "session": public_session_record(record)}

    def create_session(
        self,
        initial_state: Any,
        goal: Any,
        *,
        notify_url: Any = None,
        notify_secret: Any = None,
    ) -> dict[str, Any]:
        if not isinstance(initial_state, dict) or not all(
            isinstance(key, str) for key in initial_state
        ):
            raise InvocationError(422, "initial_state must be a JSON object keyed by state keys")
        if (
            not isinstance(goal, list)
            or not goal
            or not all(isinstance(key, str) and key.strip() for key in goal)
        ):
            raise InvocationError(422, "goal must be a non-empty list of state keys")
        try:
            callback_url, callback_secret = normalize_notify_spec(notify_url, notify_secret)
        except NotifyTargetError as exc:
            raise InvocationError(422, str(exc)) from exc
        goal_keys = list(dict.fromkeys(str(key).strip() for key in goal))
        session_id = uuid.uuid4().hex[:16]
        record: dict[str, Any] = {
            "schema_version": SESSION_SCHEMA_VERSION,
            "session_id": session_id,
            "created_at": utc_now_iso(),
            "initial_state": dict(initial_state),
            "state": dict(initial_state),
            "goal": goal_keys,
            "status": "unsolvable",
            "plan": None,
            "elicited_keys": [],
            "pending_keys": [],
            "key_consumers": {},
            "steps": [],
            "outcome": None,
            "error": None,
            "healing": [],
            "transitions": [],
            "plan_digest": None,
        }
        if callback_url and callback_secret:
            record["notify_url"] = callback_url
            record["notify_secret"] = callback_secret
            record["notify"] = {
                "attempts": 0,
                "delivered": False,
                "last_status": None,
                "last_error": None,
                "delivered_at": None,
            }
        self._transition(record, "created", {"goal": goal_keys})
        path = durable_write_path(_session_path(self.root, session_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_guard(path):
            return self._plan_session(record)

    def supply_input(self, session_id: str, supplied: Any) -> dict[str, Any]:
        with self._edit(session_id) as record:
            if record["status"] != "awaiting_input":
                raise InvocationError(409, f"session {session_id} is {record['status']}, not awaiting input")
            if not isinstance(supplied, dict) or not all(isinstance(key, str) for key in supplied):
                raise InvocationError(422, "input must be a JSON object keyed by state keys")
            pending = set(record["pending_keys"])
            problems = []
            if missing := sorted(pending - supplied.keys()):
                problems.append(f"missing elicited keys: {missing}")
            if extra := sorted(supplied.keys() - pending):
                problems.append(f"unexpected keys: {extra}")
            if problems:
                raise InvocationError(422, "; ".join(problems))
            record["state"].update(supplied)
            record["pending_keys"] = []
            self._transition(record, "input_accepted", {"keys": sorted(supplied)})
            return self._plan_session(record)

    def _plan_session(self, record: dict[str, Any]) -> dict[str, Any]:
        planned = self._plan_with_healing(record, set(record["state"]))
        if planned is None:
            record["status"] = "unsolvable"
            self._transition(record, "unsolvable", "no bounded capability program covers the goal")
            return {"ok": True, "session": public_session_record(self._persist(record))}
        record["plan"] = planned["program"]
        if planned["elicited_keys"]:
            record["elicited_keys"] = sorted(set(record["elicited_keys"]) | set(planned["elicited_keys"]))
            for key, consumer in planned["key_consumers"].items():
                record["key_consumers"].setdefault(key, consumer)
            record["status"] = "awaiting_input"
            record["pending_keys"] = planned["elicited_keys"]
            self._transition(record, "elicited", {"pending_keys": planned["elicited_keys"]})
            return {"ok": True, "session": public_session_record(self._persist(record))}
        self._transition(record, "planned", {"plan": planned["program"]})
        return self._start_execution(record)

    def resume_session(self, session_id: str) -> dict[str, Any]:
        with self._edit(session_id) as record:
            if record["status"] != "interrupted":
                raise InvocationError(409, f"session {session_id} is {record['status']}, not interrupted")
            self._transition(record, "resumed", {"completed_steps": len(record["steps"])})
            return self._start_execution(record)

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        with self._edit(session_id) as record:
            status = record["status"]
            if status in TERMINAL_STATUSES:
                raise InvocationError(409, f"session {session_id} is already {status}")
            if status == "running":
                signal = _CancelRequest(durable_write_path(_session_path(self.root, session_id)))
                signal.path.touch()
                if record["transitions"][-1]["kind"] != "cancel_requested":
                    self._transition(record, "cancel_requested")
            else:
                record["status"] = "cancelled"
                self._transition(record, "cancelled", f"cancelled while {status}")
            return {"ok": True, "session": public_session_record(self._persist(record))}

    # -- outbound notify --------------------------------------------------

    def _deliver_notify(self, session_id: str) -> None:
        """Make one due attempt while the outbox holds the cross-process delivery lease."""
        path = durable_write_path(_session_path(self.root, session_id))
        with file_guard(path):
            try:
                record = self._load(session_id)
            except InvocationError as error:
                if error.status == 404:
                    self.outbox.reschedule(session_id, None)
                    return  # The creator exited between marking the intent and saving its first record.
                raise
            due = _notify_at(record)
            if due is None or due > time.time():
                self.outbox.reschedule(session_id, due)
                return
            # A process can exit while the receiver is handling the POST. Charge the attempt
            # before sending it, so even an unacknowledged delivery consumes its retry budget.
            receipt = record.setdefault("notify", {})
            attempts = int(receipt.get("attempts") or 0) + 1
            receipt.update(attempts=attempts, last_status=None, last_error="response_unconfirmed", next_attempt_at=None)
            if attempts < MAX_NOTIFY_ATTEMPTS:
                receipt["next_attempt_at"] = time.time() + RETRY_DELAYS_SECONDS[attempts - 1]
            self._persist(record, notify=False)
        status, error, retry_at = post_session_notify(record["notify_url"], record["notify_secret"], record)
        with self._edit(session_id) as current:
            receipt = current["notify"]
            receipt.update(last_status=status, last_error=error or None, next_attempt_at=None)
            if 200 <= status < 300:
                receipt.update(delivered=True, delivered_at=utc_now_iso())
            elif _notify_at(current) is not None:
                receipt["next_attempt_at"] = max(time.time() + RETRY_DELAYS_SECONDS[attempts - 1], retry_at or 0.0)
            self._persist(current, notify=False)
            self.outbox.reschedule(session_id, receipt["next_attempt_at"])

    # -- execution --------------------------------------------------------

    def _start_execution(self, record: dict[str, Any]) -> dict[str, Any]:
        # The caller holds the record lock. Publish running only after acquiring
        # the worker lease, then transfer its handle to the execution thread.
        session_id = record["session_id"]
        path = durable_write_path(_session_path(self.root, session_id))
        lease = try_file_guard(path.with_suffix(".worker"))
        if lease is None:
            raise InvocationError(409, f"session {session_id} already has an execution owner")
        try:
            _CancelRequest(path).path.unlink(missing_ok=True)
            record["status"] = "running"
            self._persist(record)
            threading.Thread(
                target=self._execute, args=(session_id, path, lease), daemon=True, name=f"session-{session_id}"
            ).start()
        except BaseException:
            lease.close()
            raise
        return {"ok": True, "session": public_session_record(record)}

    def _execute(self, session_id: str, path: Path, lease: ExitStack) -> None:
        cancel_event = _CancelRequest(path)
        receipt_path = durable_write_path(self.root / ".blackhole-agent" / "session-step-receipts" / path.name)

        def checkpoint() -> None:
            with file_guard(path):
                if cancel_event.is_set():
                    raise ProcessCancelled()
                self._persist(record)

        try:
            record = self._current(session_id)
            invocable = load_invocable_capabilities(self.root)
            state = dict(record["state"])
            program = list(record["plan"] or [])
            start = len(record["steps"])
            try:
                receipt = json.loads(receipt_path.read_bytes())
            except FileNotFoundError:
                receipt = {"index": -1}
            if receipt["index"] > start:
                raise ValueError("step receipt is ahead of the session checkpoint")

            def run_step(capability_id: str) -> dict[str, Any]:
                nonlocal invocable
                item = invocable.get(capability_id)
                if item is None:
                    raise InvocationError(502, f"planned capability is no longer invocable: {capability_id}")
                step_input = {key: state[key] for key in item["requires"]}

                def invoke() -> dict[str, Any]:
                    return invoke_capability(self.root, capability_id, step_input, cancel_event=cancel_event)

                try:
                    result = invoke()
                except InvocationError as exc:
                    # Quarantined between planning and execution (a concurrent
                    # violation, or one attributed to this step): heal once
                    # under supervised re-proof and retry, like /solve does.
                    violation = (exc.extra or {}).get("violation")
                    attempted = {entry["capability_id"] for entry in record["healing"]}
                    if (
                        violation not in {"resource_quarantined", "resource_limit"}
                        or capability_id in attempted
                        or len(attempted) >= SOLVE_MAX_HEALED
                    ):
                        raise
                    # The quarantine was recorded after this session's
                    # planning snapshot; reload so the healer can see it.
                    invocable = load_invocable_capabilities(self.root)
                    entries = heal_quarantined_blockers(
                        self.root, invocable, [capability_id], attempted=attempted
                    )
                    record["healing"].extend(entries)
                    self._transition(record, "healed", {"healing": entries})
                    checkpoint()
                    if not entries or not entries[-1]["reinstated"]:
                        raise
                    invocable = load_invocable_capabilities(self.root)
                    result = invoke()
                return {
                    "capability_id": capability_id, "input": step_input,
                    "output": result["output"], "response_digest": result["response_digest"],
                }

            for index, capability_id in enumerate(program[start:], start):
                if cancel_event.is_set():
                    raise ProcessCancelled()
                if receipt["index"] == index:
                    step = receipt["step"]
                    if step["capability_id"] != capability_id:
                        raise ValueError("step receipt does not match the session plan")
                else:
                    step = run_step(capability_id)
                    write_step_receipt(receipt_path, {"index": index, "step": step})
                state.update(step["output"])
                record["state"] = state
                record["steps"].append(step)
                self._transition(
                    record,
                    "step_completed",
                    {"capability_id": capability_id, "response_digest": step["response_digest"]},
                )
                checkpoint()
                # A crash before cleanup leaves an older index that resume skips.
                with suppress(OSError):
                    receipt_path.unlink(missing_ok=True)
            outcome = {key: state[key] for key in record["goal"]}
            record["outcome"] = outcome
            record["status"] = "solved"
            record["plan_digest"] = _plan_digest(record)
            self._transition(record, "solved", {"plan_digest": record["plan_digest"]})
            checkpoint()
        except Exception as exc:
            with file_guard(path):
                record = self._load(session_id)
                if isinstance(exc, ProcessCancelled) or cancel_event.is_set():
                    record["status"] = "cancelled"
                    self._transition(record, "cancelled", "worker stopped by cancel request")
                else:
                    record["status"] = "failed"
                    record["error"] = exc.error if isinstance(exc, InvocationError) else f"{type(exc).__name__}: {exc}"
                    self._transition(record, "failed", {"error": record["error"]})
                self._persist(record)
                cancel_event.path.unlink(missing_ok=True)
                with suppress(OSError):
                    receipt_path.unlink(missing_ok=True)
        finally:
            lease.close()
