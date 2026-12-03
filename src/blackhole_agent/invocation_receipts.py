"""At-most-once admission and cross-worker receipt state for HTTP and MCP."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

from blackhole_agent.file_guard import atomic_write_text, file_guard, try_file_guard
from blackhole_agent.process_capture import ProcessCancelled

KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
ATTEMPT_PATTERN = re.compile(r"[0-9a-f]{32}\Z")


class ReceiptError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.payload = {"ok": False, "error": message, "code": code}


def validate_key(key: str) -> None:
    if not isinstance(key, str) or KEY_PATTERN.fullmatch(key) is None:
        raise ReceiptError(400, "invalid_idempotency_key", "Idempotency-Key must be 1-128 ASCII letters, digits, ._:-")


def payload_digest(payload: Any) -> str:
    """SHA-256 of canonical JSON; non-finite numbers refuse the reservation."""

    try:
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ReceiptError(400, "invalid_invocation", "invocation must contain finite JSON values") from exc
    return hashlib.sha256(encoded).hexdigest()


def request_digest(capability_id: Any, provided_input: Any) -> str:
    return payload_digest({"capability_id": capability_id, "input": provided_input})


def solve_request_digest(
    initial_state: Any,
    goal: Any,
    *,
    dry_run: bool = False,
    forage: Any = None,
) -> str:
    payload: dict[str, Any] = {"kind": "http.solve", "initial_state": initial_state, "goal": goal}
    if dry_run:
        payload["dry_run"] = True
    if forage not in (None, [], ()):
        payload["forage"] = forage
    return payload_digest(payload)


def mcp_call_digest(name: Any, arguments: Any) -> str:
    return payload_digest({"kind": "mcp.tools/call", "name": name, "arguments": arguments})


class InvocationReceipts:
    """SQLite serializes admission and lock-file lifecycle. The per-key OS
    lock spans execution and is released automatically if the owner exits.
    A released lock leaves the durable reservation in force.
    """

    def __init__(self, root: Path):
        self.path = Path(root).resolve() / ".blackhole-agent" / "invocation-receipts.sqlite3"

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        connection = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS receipts ("
                "key TEXT PRIMARY KEY, request_digest TEXT NOT NULL, "
                "status_code INTEGER, response TEXT, attempt_id TEXT, retry_from TEXT)"
            )
            columns = {column[1] for column in connection.execute("PRAGMA table_info(receipts)")}
            for column in ("attempt_id", "retry_from"):
                if column not in columns:
                    connection.execute(f"ALTER TABLE receipts ADD COLUMN {column} TEXT")
            yield connection
            connection.commit()
        except (sqlite3.Error, OSError) as exc:
            raise ReceiptError(
                503, "receipt_store_unavailable",
                "durable receipt storage unavailable; execution will not be retried automatically",
            ) from exc
        finally:
            if connection is not None:
                connection.close()

    def _owner(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("ascii")).hexdigest()
        return self.path.with_name(f"invocation-owner-{digest}")

    @staticmethod
    def _discard_owner(owner: Path) -> None:
        # The SQLite transaction excludes other openers while the guard is removed.
        with suppress(OSError):
            owner.with_suffix(".guard").unlink(missing_ok=True)

    def _pending_state(self, key: str) -> str:
        owner = self._owner(key)
        try:
            owner.with_suffix(".guard").stat()
        except FileNotFoundError:
            return "outcome_unknown"  # Includes reservations from older releases.
        lease = try_file_guard(owner)
        if lease is None:
            return "in_progress"
        lease.close()
        self._discard_owner(owner)
        return "outcome_unknown"

    def _journal(self, attempt: str) -> Path:
        return self.path.with_name(f"invocation-result-{attempt}.json")

    @staticmethod
    def _settle(db: sqlite3.Connection, key: str, attempt: str, status: int, response: str | None) -> None:
        reservation = " WHERE key = ? AND attempt_id = ? AND response IS NULL"
        if status == 429:
            # Capacity refusal consumes no dispatch. A reconciled key stays bound to its original input.
            written = db.execute("UPDATE receipts SET attempt_id = retry_from" + reservation
                                 + " AND retry_from IS NOT NULL", (key, attempt))
            if not written.rowcount:
                written = db.execute("DELETE FROM receipts" + reservation, (key, attempt))
        else:
            written = db.execute("UPDATE receipts SET status_code = ?, response = ?" + reservation,
                                 (status, response, key, attempt))
        if written.rowcount != 1:
            raise ReceiptError(503, "receipt_store_unavailable", "the original receipt reservation is unavailable")

    def _read_journal(self, row: sqlite3.Row) -> tuple[int, str | None] | None:
        try:
            attempt, digest, status, payload = json.loads(self._journal(row["attempt_id"]).read_bytes())
            if (attempt == row["attempt_id"] and digest == row["request_digest"]
                    and type(status) is int and 100 <= status < 600):
                if status == 429 and payload is None:
                    return status, None
                if status != 429 and isinstance(payload, dict):
                    return status, json.dumps(payload, sort_keys=True, allow_nan=False)
        except (FileNotFoundError, ValueError, TypeError):
            pass
        return None

    @contextmanager
    def _record(self, key: str) -> Iterator[tuple[sqlite3.Connection, sqlite3.Row | None, str]]:
        retire = None
        with self._database() as connection:
            query = "SELECT * FROM receipts WHERE key = ?"
            row = connection.execute(query, (key,)).fetchone()
            state = "completed"
            if row is not None:
                attempt = row["attempt_id"]
                if not isinstance(attempt, str) or not ATTEMPT_PATTERN.fullmatch(attempt):
                    attempt = None
                if row["response"] is None and attempt and row["retry_from"] == attempt:
                    state = "retry_authorized"
                elif row["response"] is None:
                    state = self._pending_state(key)
                    if state == "outcome_unknown" and attempt and (outcome := self._read_journal(row)):
                        self._settle(connection, key, attempt, *outcome)
                        row = connection.execute(query, (key,)).fetchone()
                        state = "retry_authorized" if row is not None and row["response"] is None else "completed"
                if state in {"completed", "retry_authorized"} and attempt:
                    retire = self._journal(attempt)
            yield connection, row, state
        # An old 429 and a new reservation can share a key. Each owns its own journal.
        if retire is not None:
            with suppress(OSError):
                retire.unlink(missing_ok=True)

    def lookup(self, key: str) -> dict[str, Any]:
        validate_key(key)
        with self._record(key) as (_, row, state):
            if row is not None:
                return {
                    "ok": True, "idempotency_key": key, "request_digest": row["request_digest"],
                    "attempt_id": row["attempt_id"], "state": state, "status_code": row["status_code"],
                    "response": json.loads(row["response"]) if state == "completed" else None,
                }
        raise ReceiptError(404, "unknown_invocation", "no invocation exists for this key")

    def reconcile(self, key: str, decision: dict[str, Any]) -> dict[str, Any]:
        """Apply a local operator's external observation to one specific orphaned attempt."""
        validate_key(key)
        if not isinstance(decision, dict):
            raise ReceiptError(400, "invalid_resolution", "expected a JSON decision object")
        fields = {"attempt_id", "request_digest", "outcome", "evidence"}
        attempt, digest = decision.get("attempt_id"), decision.get("request_digest")
        outcome, evidence = decision.get("outcome"), decision.get("evidence")
        status, response = decision.get("status_code"), decision.get("response")
        if outcome == "completed":
            fields.update(("status_code", "response"))
            if (type(status) is not int or not 200 <= status < 600 or status in {204, 205, 304, 429}
                    or not isinstance(response, dict)):
                raise ReceiptError(400, "invalid_resolution", "expected a terminal invocation status and JSON body")
        if (set(decision) != fields or outcome not in ("completed", "no_effect")
                or not isinstance(attempt, str) or not ATTEMPT_PATTERN.fullmatch(attempt)
                or not isinstance(evidence, str) or not evidence.strip()
                or not isinstance(digest, str) or not digest):
            raise ReceiptError(400, "invalid_resolution", "provide the attempt, request digest, outcome, and evidence")
        fingerprint = payload_digest(decision)
        with self._record(key) as (db, row, state):
            if row is None:
                raise ReceiptError(404, "unknown_invocation", "no invocation exists for this key")
            if row["request_digest"] != digest:
                raise ReceiptError(409, "idempotency_conflict", "the request digest does not match")
            if row["attempt_id"] != attempt:
                raise ReceiptError(409, "attempt_changed", "the decision belongs to a different attempt")
            db.execute("CREATE TABLE IF NOT EXISTS receipt_resolutions ("
                       "key TEXT NOT NULL, attempt_id TEXT NOT NULL, outcome TEXT NOT NULL, "
                       "evidence TEXT NOT NULL, decision_digest TEXT NOT NULL, "
                       "PRIMARY KEY (key, attempt_id))")
            saved = db.execute("SELECT decision_digest FROM receipt_resolutions WHERE key = ? AND attempt_id = ?",
                               (key, attempt)).fetchone()
            if saved is not None:
                if saved[0] != fingerprint:
                    raise ReceiptError(409, "resolution_conflict", "a different decision was already recorded")
            elif state != "outcome_unknown":
                raise ReceiptError(409, state, f"cannot reconcile an invocation in state {state}")
            else:
                if outcome == "completed":
                    self._settle(db, key, attempt, status, json.dumps(response, sort_keys=True, allow_nan=False))
                else:
                    db.execute("UPDATE receipts SET retry_from = attempt_id WHERE key = ?", (key,))
                db.execute("INSERT INTO receipt_resolutions (key, attempt_id, outcome, evidence, decision_digest) "
                           "VALUES (?, ?, ?, ?, ?)",
                           (key, attempt, outcome, evidence, fingerprint))
        with suppress(OSError):
            self._journal(attempt).unlink(missing_ok=True)
        return {"ok": True, "idempotency_key": key, "attempt_id": attempt, "outcome": outcome, "evidence": evidence}

    def execute(
        self,
        key: str,
        capability_id: Any,
        provided_input: Any,
        operation: Callable[[], tuple[int, dict[str, Any]]],
    ) -> tuple[int, dict[str, Any], bool]:
        """Return HTTP status, original response, and whether it was replayed."""

        return self.execute_digest(key, request_digest(capability_id, provided_input), operation)

    def execute_digest(
        self,
        key: str,
        digest: str,
        operation: Callable[[], tuple[int, dict[str, Any]]],
    ) -> tuple[int, dict[str, Any], bool]:
        """Reserve before tool execution and commit its response before delivery."""
        validate_key(key)
        if not isinstance(digest, str) or not digest:
            raise ReceiptError(400, "invalid_invocation", "request digest must be a nonempty string")
        owner = self._owner(key)
        with ExitStack() as lease:
            with self._record(key) as (connection, row, state):
                if row is not None:
                    if row["request_digest"] != digest:
                        raise ReceiptError(409, "idempotency_conflict", "key is already bound to a different invocation")
                    if row["response"] is not None:
                        return row["status_code"], json.loads(row["response"]), True
                    if state != "retry_authorized":
                        message = ("invocation is still executing" if state == "in_progress"
                                   else "execution may have had side effects. Reconcile the original attempt.")
                        raise ReceiptError(409, state, message)
                lease.enter_context(file_guard(owner, timeout=0))
                attempt = uuid4().hex
                if row is None:
                    connection.execute("INSERT INTO receipts (key, request_digest, attempt_id) VALUES (?, ?, ?)",
                                       (key, digest, attempt))
                else:
                    connection.execute("UPDATE receipts SET attempt_id = ? WHERE key = ?", (attempt, key))
            try:
                status, payload = operation()
                response = None if status == 429 else json.dumps(payload, sort_keys=True, allow_nan=False)
                journal = self._journal(attempt)
                # Close the result file before waiting for SQLite. Losing this process during
                # that wait leaves the successor both the reservation and the exact response.
                with suppress(OSError):
                    atomic_write_text(journal, json.dumps([attempt, digest, status, payload if status != 429 else None],
                                                          allow_nan=False))
                with self._database() as connection:
                    self._settle(connection, key, attempt, status, response)
                    lease.close()
                    self._discard_owner(owner)
                with suppress(OSError):
                    journal.unlink(missing_ok=True)
                return status, payload, False
            except (ProcessCancelled, ReceiptError):
                raise
            except Exception as exc:
                raise ReceiptError(500, "outcome_unknown", "execution outcome is unknown; automatic retry refused") from exc
