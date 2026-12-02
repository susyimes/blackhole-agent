"""Accept signed webhook jobs and dispatch them through the governed invocation plane."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from blackhole_agent.file_guard import atomic_write_json, file_guard, try_file_guard
from blackhole_agent.invocation_admission import ADMISSION, RETRY_AFTER_SECONDS, AdmissionLimited
from blackhole_agent.pending_outbox import PendingOutbox
from blackhole_agent.session_notify import (
    SIGNATURE_HEADER,
    sign_notify_body,
    verify_notify_signature,
)

SCHEMA_VERSION = 1
RUN_SCHEMA_VERSION = 3
ACTIVE_STATUSES = frozenset({"accepted", "running"})
INTERRUPTED_DETAIL = "Worker exited before saving its result. Check tool effects."
RECEIPT_FIELDS = ("run_id", "hook", "capability_id", "created_at")
WEBHOOK_SECRET_ENV = "BLACKHOLE_WEBHOOK_SECRET"
WEBHOOK_HOOK_ENV = "BLACKHOLE_WEBHOOK_HOOK"
WEBHOOK_DELIVERY_LIMIT_ENV = "BLACKHOLE_WEBHOOK_DELIVERY_LIMIT"
HOOKS_PATH_PREFIX = "/hooks/"
RUNS_RELATIVE = Path(".blackhole-agent") / "webhook-runs"
DELIVERIES_RELATIVE = Path(".blackhole-agent") / "webhook-deliveries.json"
MAX_DELIVERIES = 4096
MIN_SECRET_CHARS = 8
MAX_SECRET_CHARS = 128
MAX_HOOKS = 64
HOOK_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
CAPABILITY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

InvokeFn = Callable[..., dict[str, Any]]


class WebhookConfigError(ValueError):
    """Fail-closed refusal of a malformed webhook configuration."""

    def __init__(self, detail: str) -> None:
        self.payload = {
            "ok": False,
            "error": "webhook_config_invalid",
            "detail": str(detail),
        }
        super().__init__(detail)


class WebhookError(Exception):
    """Fail-closed webhook refusal with an HTTP status."""

    def __init__(self, status: int, error: str, extra: Mapping[str, Any] | None = None) -> None:
        super().__init__(error)
        self.status = int(status)
        self.error = str(error)
        self.extra = dict(extra or {})
        self.payload = {"ok": False, "error": self.error, **self.extra}


@dataclass(frozen=True)
class WebhookConfig:
    """Parsed inbound-hook allowlist. ``enabled`` is true when a secret and hooks exist."""

    secret: str = ""
    hooks: tuple[tuple[str, str], ...] = ()
    delivery_limit: int = MAX_DELIVERIES

    @property
    def enabled(self) -> bool:
        return bool(self.secret) and bool(self.hooks)

    def capability_id(self, name: str) -> str | None:
        wanted = str(name or "")
        for hook, capability_id in self.hooks:
            if hook == wanted:
                return capability_id
        return None

    def health(self) -> dict[str, Any]:
        return {
            "webhook_hooks": self.enabled,
            "webhook_hook_count": len(self.hooks),
        }


DISABLED_WEBHOOKS = WebhookConfig()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_webhook_secret(secret: Any) -> str:
    if not isinstance(secret, str):
        raise WebhookConfigError("webhook secret must be a string")
    if len(secret) < MIN_SECRET_CHARS or len(secret) > MAX_SECRET_CHARS:
        raise WebhookConfigError(
            f"webhook secret must be {MIN_SECRET_CHARS}–{MAX_SECRET_CHARS} characters"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in secret):
        raise WebhookConfigError("webhook secret must not contain control characters")
    return secret


def parse_webhook_hook_clause(raw: str) -> tuple[str, str]:
    """Parse one ``NAME=capability_id`` clause."""

    text = str(raw or "").strip()
    if not text:
        raise WebhookConfigError("webhook-hook clause is empty")
    name, separator, rest = text.partition("=")
    if not separator:
        raise WebhookConfigError("webhook-hook clause must be NAME=capability_id")
    name = name.strip()
    capability_id = rest.strip()
    if not HOOK_NAME_RE.fullmatch(name):
        raise WebhookConfigError("webhook-hook name must be 1-64 letters, digits, or ._-")
    if not CAPABILITY_ID_RE.fullmatch(capability_id):
        raise WebhookConfigError(f"webhook-hook tool id is invalid: {capability_id!r}")
    return name, capability_id


def _hooks_from_env_text(text: str) -> list[tuple[str, str]]:
    if text.startswith(("{", "[")):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WebhookConfigError(f"{WEBHOOK_HOOK_ENV} is not JSON: {exc}") from exc
        if isinstance(payload, dict):
            return [parse_webhook_hook_clause(f"{name}={value}") for name, value in payload.items()]
        if isinstance(payload, list):
            return [parse_webhook_hook_clause(str(item)) for item in payload]
        raise WebhookConfigError(f"{WEBHOOK_HOOK_ENV} JSON must be an object or array")
    return [parse_webhook_hook_clause(part) for part in re.split(r"[\n;]+", text) if part.strip()]


def resolve_webhook_config(
    secret: str | None = None,
    hooks: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> WebhookConfig:
    """Return the inbound-hook config from CLI flags or environment."""

    source = env if env is not None else os.environ
    secret_text = str(secret if secret is not None else source.get(WEBHOOK_SECRET_ENV) or "").strip()
    clauses = [parse_webhook_hook_clause(str(item)) for item in (hooks or ()) if str(item).strip()]
    if not clauses:
        clauses = _hooks_from_env_text(str(source.get(WEBHOOK_HOOK_ENV) or "").strip())
    if not secret_text and not clauses:
        return DISABLED_WEBHOOKS
    if not secret_text or not clauses:
        raise WebhookConfigError("webhook secret and at least one hook must be supplied together")
    parsed_secret = validate_webhook_secret(secret_text)
    parsed: dict[str, str] = {}
    for name, capability_id in clauses:
        if name in parsed:
            raise WebhookConfigError(f"webhook-hook name is duplicated: {name}")
        parsed[name] = capability_id
        if len(parsed) > MAX_HOOKS:
            raise WebhookConfigError(f"at most {MAX_HOOKS} webhook hooks are allowed")
    try:
        limit = int(source.get(WEBHOOK_DELIVERY_LIMIT_ENV, MAX_DELIVERIES))
    except (ValueError, TypeError):
        limit = 0
    if limit < 1:
        raise WebhookConfigError(f"{WEBHOOK_DELIVERY_LIMIT_ENV} must be a positive integer")
    return WebhookConfig(secret=parsed_secret, hooks=tuple(parsed.items()), delivery_limit=limit)


def parse_hooks_path(path: str) -> str | None:
    """Return the single ``/hooks/{segment}`` name, or None when the path is not a hook route."""

    raw = str(path or "").split("?", 1)[0]
    if raw in {"/hooks", "/hooks/"}:
        return ""
    if not raw.startswith(HOOKS_PATH_PREFIX):
        return None
    rest = raw[len(HOOKS_PATH_PREFIX) :]
    if not rest or "/" in rest:
        return None
    return rest


def public_run_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """HTTP copy of a run: no secret, stable keys."""

    return {
        "ok": True,
        "artifacts": list(record.get("artifacts") or []),
        "capability_id": record.get("capability_id"),
        "error": record.get("error"),
        "hook": record.get("hook"),
        "invocation_id": record.get("invocation_id"),
        "output": record.get("output"),
        "run_id": record.get("run_id"),
        "status": record.get("status"),
        **({"reconciled": True} if record.get("reconciled") else {}),
    }


class WebhookPlane:
    """Accept signed POSTs, run the mapped tool in the background, and serve run status."""

    def __init__(
        self,
        root: Path,
        config: WebhookConfig,
        *,
        invoke: InvokeFn | None = None,
        delivery_limit: int | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.config = config
        self._invoke = invoke
        self._runs = self.root / RUNS_RELATIVE
        self._outbox = PendingOutbox(self._runs / ".dispatch-pending", self._dispatch,
                                    lease_suffix=".json", eligible=self._eligible)
        self._delivery_limit = config.delivery_limit if delivery_limit is None else int(delivery_limit)
        if self._delivery_limit < 1:
            raise ValueError("delivery_limit must be at least 1")

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def start(self) -> None:
        if self.enabled and self._invoke is not None:
            self._outbox.wake(watch=True)

    def stop(self) -> None:
        self._outbox.close()

    def health(self) -> dict[str, Any]:
        return {**self.config.health(), "webhook_replay_guard": self.enabled}

    def get_run(self, run_id: str) -> dict[str, Any]:
        if not self.enabled:
            raise WebhookError(404, "webhook_disabled")
        ident = str(run_id or "")
        if RUN_ID_RE.fullmatch(ident) is None:
            raise WebhookError(400, "run_id must be 1-128 ASCII letters, digits, ._:-")
        path = self._runs / f"{ident}.json"
        record = self._read_run(path)
        if not self._may_be_interrupted(record):
            return public_run_record(record)
        try:
            lease = try_file_guard(path)
            if lease is not None:
                with lease:
                    # The worker could have finished between our first read and the lock.
                    record = self._read_run(path)
                    if self._may_be_interrupted(record):
                        record.update(status="interrupted", error=INTERRUPTED_DETAIL)
                        atomic_write_json(path, record)
        except OSError as exc:
            raise WebhookError(500, "webhook_run_unavailable") from exc
        return public_run_record(record)

    @staticmethod
    def _may_be_interrupted(record: Mapping[str, Any]) -> bool:
        return (
            record.get("schema_version") in {2, RUN_SCHEMA_VERSION}
            and record.get("status") in ACTIVE_STATUSES
            and "pending_input" not in record
        )

    def reconcile_run(self, run_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        """Record an operator-observed outcome on the original interrupted run."""
        current = self.get_run(run_id)
        if current["status"] != "interrupted" and not current.get("reconciled"):
            raise WebhookError(409, "webhook_run_not_interrupted")
        output, error = decision.get("output"), decision.get("error")
        if set(decision) == {"output"} and isinstance(output, dict):
            status = "completed"
        elif set(decision) == {"error"} and isinstance(error, str) and error.strip() and len(error) <= 400:
            status = "failed"
        else:
            raise WebhookError(422, "supply an output object or an error message of 1-400 characters")
        try:
            serialized = json.dumps(decision, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise WebhookError(422, "invalid_webhook_resolution") from exc
        path = self._runs / f"{run_id}.json"
        try:
            # Once interrupted, a run can only be settled. A competing operator holds this lock briefly.
            with file_guard(path):
                record = self._read_run(path)
                if record.get("status") == "interrupted":
                    record.update(status=status, output=output, error=error, reconciled=True)
                    atomic_write_json(path, record, ensure_ascii=True)
                else:
                    saved = {key: record.get(key) for key in decision}
                    if not record.get("reconciled") or json.dumps(saved, sort_keys=True) != serialized:
                        raise WebhookError(409, "webhook_resolution_conflict")
        except OSError as exc:
            raise WebhookError(500, "webhook_run_unavailable") from exc
        return public_run_record(record)

    def accept_post(self, name: str, raw_body: bytes, signature_header: str | None) -> dict[str, Any]:
        if not self.enabled:
            raise WebhookError(404, "webhook_disabled")
        hook = str(name or "")
        if not HOOK_NAME_RE.fullmatch(hook):
            raise WebhookError(404, "hook_unknown")
        if not raw_body:
            raise WebhookError(400, "missing or oversized body")
        header = str(signature_header or "")
        if not header.strip():
            raise WebhookError(401, "webhook_signature_required")
        if not verify_notify_signature(self.config.secret, raw_body, header):
            raise WebhookError(401, "webhook_signature_invalid")
        capability_id = self.config.capability_id(hook)
        if capability_id is None:
            raise WebhookError(404, "hook_unknown")
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookError(400, f"body is not valid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise WebhookError(400, "body must be a JSON object")
        provided_input = body.get("input") if "input" in body else body
        if not isinstance(provided_input, dict):
            raise WebhookError(422, "input must be a JSON object")
        if self._invoke is None:
            raise WebhookError(500, "webhook_invoke_unbound")
        run_id = uuid.uuid4().hex
        record = {
            "schema_version": RUN_SCHEMA_VERSION,
            "artifacts": [],
            "capability_id": capability_id,
            "created_at": _utc_now_iso(),
            "error": None,
            "hook": hook,
            "invocation_id": None,
            "output": None,
            "run_id": run_id,
            "status": "accepted",
        }
        path = self._runs / f"{run_id}.json"
        self._reserve(raw_body, dict(record, pending_input=provided_input), path)
        return public_run_record(record)

    def _queue_run(self, path: Path, record: dict[str, Any]) -> None:
        run_id = record["run_id"]
        with file_guard(path):
            self._outbox.mark(run_id)
            atomic_write_json(path, record)
        try:
            self._outbox.wake()
        except (RuntimeError, OSError) as exc:
            raise WebhookError(503, "webhook_worker_unavailable", {"run_id": run_id}) from exc

    def _eligible(self, run_id: str) -> bool:
        try:
            record = self._read_run(self._runs / f"{run_id}.json")
        except WebhookError:
            return True  # The worker handles an absent or unreadable record under its lease.
        return "pending_input" not in record or self.config.capability_id(record.get("hook")) == record.get("capability_id")

    def _dispatch(self, run_id: str) -> None:
        """Consume a pending job while the outbox owns the run lease."""
        path = self._runs / f"{run_id}.json"
        try:
            record = self._read_run(path)
        except WebhookError as error:
            if error.status != 404:
                raise
            self._outbox.reschedule(run_id, None)
            return
        if record["status"] == "accepted" and "pending_input" in record:
            if self._invoke is None or self.config.capability_id(record["hook"]) != record["capability_id"]:
                return
            slot = ADMISSION.sequence(self.root)
            with slot:
                try:
                    slot.reserve()
                except AdmissionLimited:
                    self._outbox.reschedule(run_id, time.time() + RETRY_AFTER_SECONDS)
                    return
                # The running checkpoint marks the boundary after which a retry could repeat tool effects.
                inputs = record.pop("pending_input")
                record["status"] = "running"
                atomic_write_json(path, record)
                self._run_tool(path, record, inputs, self._invoke)
        self._outbox.reschedule(run_id, None)

    def _run_tool(self, path: Path, record: dict[str, Any], inputs: dict[str, Any], invoke: InvokeFn) -> None:
        try:
            result = invoke(self.root, record["capability_id"], inputs, cancel_event=None)
            result = result if isinstance(result, Mapping) else {}
            output = result.get("output")
            record.update(
                status="completed", output=dict(output) if isinstance(output, Mapping) else output,
                artifacts=list(result.get("artifacts") or []), invocation_id=result.get("invocation_id"),
            )
        except Exception as exc:
            error = str(getattr(exc, "error", None) or f"{type(exc).__name__}: {exc}")
            record.update(status="failed", error=error[:400])
        atomic_write_json(path, record, ensure_ascii=True)

    @staticmethod
    def _delivery_index(path: Path) -> dict[str, dict[str, str] | None]:
        """Preserve FIFO order and legacy reservations that never recorded a run id."""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        fingerprints = payload["fingerprints"]
        receipts = payload.get("receipts", {})
        if not isinstance(fingerprints, list) or not isinstance(receipts, dict):
            raise ValueError("invalid webhook delivery index")
        if not all(isinstance(key, str) for key in fingerprints):
            raise ValueError("invalid webhook fingerprint")
        for receipt in receipts.values():
            if not isinstance(receipt, dict) or not all(isinstance(receipt.get(k), str) for k in RECEIPT_FIELDS):
                raise ValueError("invalid webhook receipt")
            if not re.fullmatch(r"[a-f0-9]{32}", receipt["run_id"]):
                raise ValueError("invalid webhook run id")
        return {key: receipts.get(key) for key in fingerprints}

    def _retry_details(self, original: dict[str, str] | None, attempt: dict[str, Any]) -> dict[str, str]:
        if original is None or any(original[key] != attempt[key] for key in ("hook", "capability_id")):
            return {}
        run_id = original["run_id"]
        path = self._runs / f"{run_id}.json"
        try:
            path.stat()
        except FileNotFoundError:
            # The index guard excludes concurrent admission. Dispatch requires a saved run,
            # so the signed redelivery can supply the input for this reservation.
            self._queue_run(path, dict(attempt, run_id=run_id, created_at=original["created_at"]))
        return {"run_id": run_id}

    def _make_room(self, deliveries: dict[str, dict[str, str] | None]) -> None:
        """Evict the oldest finished deliveries under the admission lock."""
        if len(deliveries) < self._delivery_limit:
            return
        pending = self._outbox.pending_ids()
        for fingerprint, receipt in tuple(deliveries.items()):
            if receipt is not None:
                run_id = receipt["run_id"]
                if run_id in pending:
                    continue
                # Older workers hold the run lease through execution without an outbox marker.
                lease = try_file_guard(self._runs / f"{run_id}.json")
                if lease is None:
                    continue
                lease.close()
            del deliveries[fingerprint]
            if len(deliveries) < self._delivery_limit:
                return
        raise WebhookError(429, "webhook_queue_full", {"retry_after": RETRY_AFTER_SECONDS})

    def _reserve(self, raw: bytes, record: dict[str, Any], run_path: Path) -> None:
        index_path = self.root / DELIVERIES_RELATIVE
        fingerprint = hashlib.sha256(raw).hexdigest()
        try:
            run_path.parent.mkdir(parents=True, exist_ok=True)
            with file_guard(index_path):
                deliveries = self._delivery_index(index_path)
                if fingerprint in deliveries:
                    raise WebhookError(409, "webhook_replayed", self._retry_details(deliveries[fingerprint], record))
                self._make_room(deliveries)
                deliveries[fingerprint] = {key: record[key] for key in RECEIPT_FIELDS}
                atomic_write_json(index_path, {
                    "schema_version": SCHEMA_VERSION, "fingerprints": list(deliveries),
                    "receipts": {key: receipt for key, receipt in deliveries.items() if receipt is not None},
                })
                self._queue_run(run_path, record)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise WebhookError(500, "webhook_replay_store_unreadable") from exc

    @staticmethod
    def _read_run(path: Path) -> dict[str, Any]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("invalid webhook run")
            return record
        except FileNotFoundError as exc:
            raise WebhookError(404, "webhook_run_unknown") from exc
        except (OSError, ValueError) as exc:
            raise WebhookError(500, "webhook_run_unreadable") from exc


def sign_webhook_body(secret: str, body: bytes) -> str:
    """Return the GitHub-style ``sha256=`` header for ``body``."""

    return sign_notify_body(secret, body)


__all__ = [
    "DISABLED_WEBHOOKS",
    "SIGNATURE_HEADER",
    "WEBHOOK_DELIVERY_LIMIT_ENV",
    "WEBHOOK_HOOK_ENV",
    "WEBHOOK_SECRET_ENV",
    "WebhookConfig",
    "WebhookConfigError",
    "WebhookError",
    "WebhookPlane",
    "parse_hooks_path",
    "parse_webhook_hook_clause",
    "public_run_record",
    "resolve_webhook_config",
    "sign_webhook_body",
    "validate_webhook_secret",
]
