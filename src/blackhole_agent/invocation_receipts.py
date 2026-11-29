"""At-most-once admission and cross-worker receipt state for HTTP and MCP."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, Callable, Iterator

from blackhole_agent.file_guard import file_guard, try_file_guard
from blackhole_agent.process_capture import ProcessCancelled

KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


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
                "status_code INTEGER, response TEXT)"
            )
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

    def lookup(self, key: str) -> dict[str, Any]:
        validate_key(key)
        with self._database() as connection:
            row = connection.execute("SELECT * FROM receipts WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise ReceiptError(404, "unknown_invocation", "no invocation exists for this key")
            completed = row["response"] is not None
            state = "completed" if completed else self._pending_state(key)
        return {
            "ok": True,
            "idempotency_key": key,
            "request_digest": row["request_digest"],
            "state": state,
            "status_code": row["status_code"],
            "response": json.loads(row["response"]) if completed else None,
        }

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
            with self._database() as connection:
                row = connection.execute("SELECT * FROM receipts WHERE key = ?", (key,)).fetchone()
                if row is not None:
                    if row["request_digest"] != digest:
                        raise ReceiptError(409, "idempotency_conflict", "key is already bound to a different invocation")
                    if row["response"] is not None:
                        return row["status_code"], json.loads(row["response"]), True
                    state = self._pending_state(key)
                    raise ReceiptError(
                        409, state,
                        "invocation is still executing" if state == "in_progress" else
                        "execution may already have had side effects; reconcile its outcome before using a new key",
                    )
                lease.enter_context(file_guard(owner, timeout=0))
                connection.execute("INSERT INTO receipts (key, request_digest) VALUES (?, ?)", (key, digest))
            try:
                status, payload = operation()
                response = None if status == 429 else json.dumps(payload, sort_keys=True, allow_nan=False)
                with self._database() as connection:
                    if response is None:
                        # Admission refused before a tool ran, so a later retry can use the key.
                        connection.execute("DELETE FROM receipts WHERE key = ?", (key,))
                    else:
                        connection.execute(
                            "UPDATE receipts SET status_code = ?, response = ? WHERE key = ?", (status, response, key),
                        )
                    lease.close()
                    self._discard_owner(owner)
                return status, payload, False
            except (ProcessCancelled, ReceiptError):
                raise
            except Exception as exc:
                raise ReceiptError(500, "outcome_unknown", "execution outcome is unknown; automatic retry refused") from exc
