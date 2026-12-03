"""Durable interval jobs for the opt-in HTTP schedules API.

One elected owner starts due jobs in deadline order and journals outcomes before
settling them in SQLite. A successor pauses only fires with uncertain outcomes.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from blackhole_agent.file_guard import atomic_write_text, try_file_guard
from blackhole_agent.invocation_admission import ADMISSION, AdmissionLimited, AdmissionSequence
from blackhole_agent.invocation_receipts import payload_digest, validate_key

SCHEMA_VERSION = 1
SCHEDULE_ENV = "BLACKHOLE_SCHEDULE"
SCHEDULES_PATH = "/schedules"
SCHEDULES_PATH_PREFIX = "/schedules/"
DB_RELATIVE = Path(".blackhole-agent") / "invocation-schedules.sqlite3"
GUARD_RELATIVE = Path(".blackhole-agent") / "invocation-schedules.guard"
MIN_EVERY_SECONDS = 1
MAX_EVERY_SECONDS = 86_400
MAX_SCHEDULES = 64
WORKER_POLL_SECONDS = 0.2
CAPABILITY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SCHEDULE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
UNCERTAIN_OUTCOME = "schedule_outcome_unknown: inspect effects before acknowledging the interruption"

InvokeFn = Callable[..., dict[str, Any]]


class ScheduleError(Exception):
    """Fail-closed schedule refusal with an HTTP status."""

    def __init__(self, status: int, error: str, extra: Mapping[str, Any] | None = None) -> None:
        super().__init__(error)
        self.status = int(status)
        self.error = str(error)
        self.extra = dict(extra or {})
        self.payload = {"ok": False, "error": self.error, **self.extra}


def _iso_from_unix(value: float) -> str:
    return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def resolve_schedule_enabled(
    flag: bool | None = None, *, env: Mapping[str, str] | None = None
) -> bool:
    """Return whether POST /schedules is opted in (CLI flag or env)."""

    if flag:
        return True
    source = env if env is not None else os.environ
    text = str(source.get(SCHEDULE_ENV) or "").strip().lower()
    return text in {"1", "true", "yes", "on"}


def parse_schedules_path(path: str) -> str | None:
    """Return ``''`` for the collection, an id for ``/schedules/{id}``, or None."""

    raw = str(path or "").split("?", 1)[0]
    if raw == SCHEDULES_PATH:
        return ""
    name = raw.removeprefix(SCHEDULES_PATH_PREFIX)
    return name if name != raw and "/" not in name else None


def public_schedule_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """HTTP copy of a schedule: stable keys, ISO timestamps."""

    next_fire = record.get("next_fire_at")
    if isinstance(next_fire, (int, float)):
        next_fire = _iso_from_unix(float(next_fire))
    last_run = record.get("last_run_at")
    if isinstance(last_run, (int, float)):
        last_run = _iso_from_unix(float(last_run))
    return {
        "ok": True,
        "capability_id": record.get("capability_id"),
        "created_at": record.get("created_at"),
        "every_seconds": int(record.get("every_seconds") or 0),
        "input": dict(record.get("input") or {}),
        "interruption_id": record.get("interruption_id") if record.get("last_status") == "interrupted" else None,
        "last_error": record.get("last_error"),
        "last_invocation_id": record.get("last_invocation_id"),
        "last_output": record.get("last_output"),
        "last_run_at": last_run,
        "last_status": record.get("last_status"),
        "next_fire_at": next_fire,
        "run_count": int(record.get("run_count") or 0),
        "schedule_id": record.get("schedule_id"),
        "schema_version": SCHEMA_VERSION,
    }


class SchedulePlane:
    """Persist interval schedules and fire them on a background worker."""

    def __init__(
        self,
        root: Path,
        *,
        enabled: bool = False,
        invoke: InvokeFn | None = None,
        durable_invoke: InvokeFn | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.enabled = bool(enabled)
        self._invoke = invoke
        self._durable_invoke = durable_invoke
        self._lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._guard: ExitStack | None = None
        self._in_flight: set[str] = set()
        self._outcome_dir = self.db_path.with_suffix(".outcomes")
        self._deferred: dict[str, list[Any]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if self.enabled:
            with _schedule_database(self.db_path, initialize=True):
                pass  # Initialize the table before serving requests.

    @property
    def db_path(self) -> Path:
        return self.root / DB_RELATIVE

    def health(self) -> dict[str, Any]:
        count = 0
        if self.enabled:
            try:
                count = len(self.list_schedules())
            except ScheduleError:
                count = 0
        return {
            "schedules": self.enabled,
            "schedule_count": count,
            "scheduler_role": "disabled" if not self.enabled else ("owner" if self._guard is not None else "standby"),
        }

    def start(self) -> None:
        if not self.enabled or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="invocation-schedules",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
        if thread is None or not thread.is_alive():
            self._thread = None
        with self._dispatch_lock:
            self._release_if_idle()

    def create(
        self,
        capability_id: str,
        provided_input: Mapping[str, Any],
        every_seconds: Any,
        *,
        idempotency_key: str | None = None,
        validate_tool: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise ScheduleError(400, "schedules_disabled")
        ident = str(capability_id or "")
        if CAPABILITY_ID_RE.fullmatch(ident) is None:
            raise ScheduleError(400, "capability_id must be 1-128 letters, digits, or ._-:")
        if not isinstance(provided_input, Mapping):
            raise ScheduleError(422, "input must be a JSON object")
        try:
            interval = int(every_seconds)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ScheduleError(400, "every_seconds must be an integer") from exc
        if isinstance(every_seconds, bool) or interval < MIN_EVERY_SECONDS or interval > MAX_EVERY_SECONDS:
            raise ScheduleError(
                400,
                f"every_seconds must be {MIN_EVERY_SECONDS}–{MAX_EVERY_SECONDS}",
            )
        schedule_id = uuid.uuid4().hex
        payload = {str(key): value for key, value in provided_input.items()}
        input_text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = None
        if idempotency_key is not None:
            validate_key(idempotency_key)
            digest = payload_digest([ident, payload, interval])
        with self._lock, self._database() as connection:
            if digest is not None:
                prior = connection.execute(
                    "SELECT s.*, k.schedule_id AS created_id, k.request_digest FROM schedule_creation_keys k "
                    "LEFT JOIN schedules s ON s.schedule_id = k.schedule_id WHERE k.key = ?",
                    (idempotency_key,),
                ).fetchone()
                if prior is not None:
                    if digest != prior["request_digest"]:
                        raise ScheduleError(409, "idempotency_conflict")
                    if prior["schedule_id"] is None:
                        raise ScheduleError(410, "schedule_cancelled", {"schedule_id": prior["created_id"]})
                    return {**public_schedule_record(self._row_to_record(prior)), "idempotency_replayed": True}
            if validate_tool is not None:
                validate_tool(ident)
            if connection.execute("SELECT COUNT(*) FROM schedules").fetchone()[0] >= MAX_SCHEDULES:
                raise ScheduleError(429, "schedule_limit", extra={"max_schedules": MAX_SCHEDULES})
            now = time.time()
            connection.execute(
                "INSERT INTO schedules (schedule_id, capability_id, input_json, every_seconds, created_at, next_fire_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (schedule_id, ident, input_text, interval, _iso_from_unix(now), now),
            )
            if digest is not None:
                # Keep this receipt after DELETE so a delayed retry cannot rearm the job.
                connection.execute(
                    "INSERT INTO schedule_creation_keys VALUES (?, ?, ?)", (idempotency_key, digest, schedule_id),
                )
            return self._read_schedule(connection, schedule_id)

    def _checked_id(self, schedule_id: str) -> str:
        if not self.enabled:
            raise ScheduleError(400, "schedules_disabled")
        ident = str(schedule_id or "")
        if SCHEDULE_ID_RE.fullmatch(ident) is None:
            raise ScheduleError(400, "schedule_id must be 1-128 ASCII letters, digits, ._:-")
        return ident

    def get(self, schedule_id: str) -> dict[str, Any]:
        ident = self._checked_id(schedule_id)
        with self._lock, self._database() as connection:
            return self._read_schedule(connection, ident)

    def list_schedules(self) -> list[dict[str, Any]]:
        if not self.enabled:
            raise ScheduleError(400, "schedules_disabled")
        with self._lock, self._database() as connection:
            rows = connection.execute(
                "SELECT * FROM schedules ORDER BY created_at ASC, schedule_id ASC"
            ).fetchall()
        return [public_schedule_record(self._row_to_record(row)) for row in rows]

    def delete(self, schedule_id: str) -> dict[str, Any]:
        ident = self._checked_id(schedule_id)
        with self._lock, self._database() as connection:
            payload = self._read_schedule(connection, ident)
            connection.execute("DELETE FROM schedules WHERE schedule_id = ?", (ident,))
        # Deletion stops future fires, not a tool already executing. Keep its
        # ownership until the worker exits, even when its row is gone.
        payload["cancelled"] = True
        payload["last_status"] = "cancelled"
        return payload

    def reconcile(self, schedule_id: str, interruption_id: Any) -> dict[str, Any]:
        """Acknowledge one uncertain fire and rearm from its saved cadence."""
        ident = self._checked_id(schedule_id)
        if not isinstance(interruption_id, str) or not re.fullmatch(r"[a-f0-9]{32}", interruption_id):
            raise ScheduleError(400, "invalid_schedule_interruption_id")
        with self._lock, self._database() as connection:
            saved = self._read_schedule(connection, ident)
            if saved["last_status"] != "interrupted" or saved["interruption_id"] != interruption_id:
                raise ScheduleError(409, "schedule_interruption_changed")
            deadline, interval = connection.execute(
                "SELECT next_fire_at, every_seconds FROM schedules WHERE schedule_id = ?", (ident,),
            ).fetchone()
            elapsed = time.time() - deadline
            deadline += max(0, math.floor(elapsed / interval) + 1) * interval
            connection.execute(
                "UPDATE schedules SET last_status = 'reconciled', last_error = ?, interruption_id = NULL, "
                "next_fire_at = ? WHERE schedule_id = ?",
                ("schedule_outcome_unknown: acknowledged by operator", deadline, ident),
            )
            return self._read_schedule(connection, ident)

    def dispatch_due(self, *, now: float | None = None) -> int:
        """Only the root's scheduler owner may reserve and start due fires."""

        if not self.enabled:
            return 0
        with self._dispatch_lock:
            if self._stop.is_set() or not self._acquire_ownership():
                return 0
            with self._lock:
                for fire_id in tuple(self._deferred):
                    self._write_outcome(fire_id)
            moment = time.time() if now is None else float(now)
            started = 0
            for schedule_id in self._due(moment):
                try:
                    started += self._start_due(schedule_id, now)
                except AdmissionLimited:
                    break  # All remaining deadlines stay due, in their original order.
            return started

    def _start_due(self, schedule_id: str, now: float | None) -> bool:
        with self._lock:
            if schedule_id in self._in_flight:
                return False
        with ExitStack() as pending:
            slot = ADMISSION.sequence(self.root)
            pending.callback(slot.close)
            slot.reserve()
            claimed = self._claim_due(schedule_id, time.time() if now is None else float(now))
            if claimed is None:
                return False
            with self._lock:
                self._in_flight.add(schedule_id)
            try:
                threading.Thread(
                    target=self._run_tool, args=(claimed, slot), name=f"schedule-run-{schedule_id[:8]}", daemon=False,
                ).start()
            except Exception:
                with self._lock:
                    self._in_flight.discard(schedule_id)
                self._finish(claimed["interruption_id"], status="failed", error="schedule_worker_start_failed")
                raise
            pending.pop_all()  # The started worker now owns the slot.
        return True

    def _acquire_ownership(self) -> bool:
        """Nonblocking OS lock; never unlink its file or expire a live owner."""

        if self._guard is not None:
            return True
        path = self.root / GUARD_RELATIVE
        path.parent.mkdir(parents=True, exist_ok=True)
        self._guard = try_file_guard(path.with_suffix(""))
        if self._guard is None:
            return False
        try:
            self._recover_outcomes()
        except BaseException:
            self._release_ownership()
            raise
        return True

    def _release_ownership(self) -> None:
        guard = self._guard
        if guard is not None:
            # Closing releases the OS lock on both supported platforms.
            guard.close()
            self._guard = None

    def _release_if_idle(self) -> None:
        with self._lock:
            if not self._in_flight:
                self._deferred.clear()
                self._release_ownership()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.dispatch_due()
            except Exception:
                pass
            self._stop.wait(WORKER_POLL_SECONDS)

    def _run_tool(self, record: dict[str, Any], slot: AdmissionSequence) -> None:
        schedule_id = record["schedule_id"]
        fire_id = record["interruption_id"]
        committing = False

        def commit(result: dict[str, Any]) -> None:
            nonlocal committing
            committing = True
            output = result.get("output") if isinstance(result, Mapping) else None
            invocation_id = result.get("invocation_id") if isinstance(result, Mapping) else None
            self._finish(
                fire_id, status="completed", output=dict(output) if isinstance(output, Mapping) else output,
                invocation_id=invocation_id if isinstance(invocation_id, str) else None,
            )

        try:
            with slot:
                try:
                    args = (self.root, record["capability_id"], record["input"])
                    if self._invoke is not None:
                        commit(self._invoke(*args, cancel_event=None))
                    elif self._durable_invoke is not None:
                        self._durable_invoke(*args, cancel_event=None, commit_result=commit)
                    else:
                        raise ScheduleError(500, "schedule_invoke_unbound")
                except Exception as exc:
                    if committing:
                        raise  # A persistence error cannot certify a failed tool invocation.
                    error = str(getattr(exc, "error", None) or f"{type(exc).__name__}: {exc}")
                    self._finish(fire_id, status="failed", error=error[:400])
        finally:
            with self._lock:
                self._in_flight.discard(schedule_id)
            with self._dispatch_lock:
                if self._stop.is_set():
                    self._release_if_idle()

    def _finish(
        self,
        fire_id: str,
        *,
        status: str,
        error: str | None = None,
        output: Any = None,
        invocation_id: str | None = None,
    ) -> None:
        output_text = None if output is None else json.dumps(output, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._deferred[fire_id] = [status, error, output_text, invocation_id, time.time()]
            self._write_outcome(fire_id)

    def _write_outcome(self, fire_id: str) -> None:
        path = self._outcome_dir / f"{fire_id}.json"
        outcome = self._deferred[fire_id]
        with suppress(OSError):
            if not path.is_file():
                atomic_write_text(path, json.dumps(outcome))
        try:
            with self._database() as connection:
                connection.execute(
                    "UPDATE schedules SET last_status = ?, last_error = ?, last_output = ?, "
                    "last_invocation_id = ?, last_run_at = ?, run_count = run_count + 1, interruption_id = NULL "
                    "WHERE interruption_id = ? AND last_status = 'running'", (*outcome, fire_id),
                )
        except (sqlite3.Error, OSError):
            return
        with suppress(OSError):
            path.unlink(missing_ok=True)
        del self._deferred[fire_id]

    def _due(self, now: float) -> list[str]:
        with self._lock, self._database() as connection:
            rows = connection.execute(
                "SELECT schedule_id FROM schedules WHERE next_fire_at <= ? "
                "AND last_status IN ('pending', 'completed', 'failed', 'reconciled') "
                "ORDER BY next_fire_at ASC, schedule_id ASC",
                (float(now),),
            ).fetchall()
        return [row["schedule_id"] for row in rows]

    def _read_schedule(self, connection: sqlite3.Connection, schedule_id: str) -> dict[str, Any]:
        row = connection.execute("SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)).fetchone()
        if row is None:
            raise ScheduleError(404, "schedule_unknown")
        return public_schedule_record(self._row_to_record(row))

    def _claim_due(self, schedule_id: str, now: float) -> dict[str, Any] | None:
        # Re-read inside the reservation transaction: a concurrent DELETE
        # may have removed a row returned by _due(). Never resurrect it.
        with self._lock, self._database() as connection:
            row = connection.execute(
                "SELECT * FROM schedules WHERE schedule_id = ? AND next_fire_at <= ? "
                "AND last_status IN ('pending', 'completed', 'failed', 'reconciled')",
                (schedule_id, now),
            ).fetchone()
            if row is None:
                return None
            # While running, the interruption token identifies this reservation.
            fire_id = uuid.uuid4().hex
            connection.execute(
                "UPDATE schedules SET last_status = 'running', next_fire_at = ?, interruption_id = ? "
                "WHERE schedule_id = ?", (now + int(row["every_seconds"]), fire_id, schedule_id),
            )
            return {**self._row_to_record(row), "interruption_id": fire_id}

    def _recover_outcomes(self) -> None:
        with self._lock:
            for path in self._outcome_dir.glob("*.json"):
                with suppress(ValueError):
                    outcome = json.loads(path.read_text(encoding="utf-8"))
                    if (isinstance(outcome, list) and len(outcome) == 5 and outcome[0] in ("completed", "failed")
                            and all(value is None or isinstance(value, str) for value in outcome[1:4])
                            and isinstance(outcome[4], (int, float))):
                        self._deferred[path.stem] = outcome
            known = ", ".join("?" for _ in self._deferred)
            with self._database() as connection:
                connection.execute(
                    "UPDATE schedules SET last_status = 'interrupted', last_error = ?, "
                    "interruption_id = lower(hex(randomblob(16))) WHERE last_status = 'running' "
                    f"AND coalesce(interruption_id, '') NOT IN ({known})",
                    (UNCERTAIN_OUTCOME, *self._deferred),
                )

    def _database(self) -> AbstractContextManager[sqlite3.Connection]:
        return _schedule_database(self.db_path)

    def _row_to_record(self, row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        try:
            provided_input = json.loads(record.pop("input_json"))
        except (TypeError, json.JSONDecodeError):
            provided_input = {}
        record["input"] = provided_input if isinstance(provided_input, dict) else {}
        output = record["last_output"]
        if isinstance(output, str) and output:
            try:
                record["last_output"] = json.loads(output)
            except json.JSONDecodeError:
                pass
        return record


@contextmanager
def _schedule_database(path: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        if initialize:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schedule_creation_keys "
                "(key TEXT PRIMARY KEY, request_digest TEXT NOT NULL, schedule_id TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schedules (schedule_id TEXT PRIMARY KEY, capability_id TEXT NOT NULL, "
                "input_json TEXT NOT NULL, every_seconds INTEGER NOT NULL, created_at TEXT NOT NULL, "
                "next_fire_at REAL NOT NULL, run_count INTEGER NOT NULL DEFAULT 0, last_run_at REAL, "
                "last_status TEXT NOT NULL DEFAULT 'pending', last_output TEXT, last_error TEXT, "
                "last_invocation_id TEXT, interruption_id TEXT)"
            )
            if "interruption_id" not in {row["name"] for row in connection.execute("PRAGMA table_info(schedules)")}:
                connection.execute("ALTER TABLE schedules ADD COLUMN interruption_id TEXT")
                connection.execute(
                    "UPDATE schedules SET interruption_id = lower(hex(randomblob(16))), last_error = ? "
                    "WHERE last_status = 'interrupted'",
                    (UNCERTAIN_OUTCOME,),
                )
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


__all__ = [
    "MAX_EVERY_SECONDS",
    "MAX_SCHEDULES",
    "MIN_EVERY_SECONDS",
    "SCHEDULE_ENV",
    "ScheduleError",
    "SchedulePlane",
    "parse_schedules_path",
    "public_schedule_record",
    "resolve_schedule_enabled",
]
