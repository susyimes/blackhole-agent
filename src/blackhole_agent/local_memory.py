"""Local first-party memory tool with privacy guards."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from blackhole_agent.file_guard import file_guard, json_text, replace_file

MemoryAction = Literal["write", "read", "list", "delete", "apply"]

KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
NAMESPACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b")),
    ("github_fine_grained_token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("assignment_secret", re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\b\s*[:=]\s*\S+")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("us_ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
)


class MemoryPrivacyError(ValueError):
    """Raised when a memory write attempts to store secret or private data."""


class MemoryIsolationError(ValueError):
    """Raised when a memory path would escape its configured root."""


@dataclass(frozen=True)
class MemoryEntry:
    """A single non-secret memory item."""

    key: str
    value: str
    tags: tuple[str, ...] = ()
    created_at: str = field(default_factory=lambda: utc_now_iso())
    updated_at: str = field(default_factory=lambda: utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "created_at": self.created_at,
            "key": self.key,
            "tags": list(self.tags),
            "updated_at": self.updated_at,
            "value": self.value,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MemoryEntry":
        return cls(
            key=str(payload.get("key") or ""),
            value=str(payload.get("value") or ""),
            tags=tuple(str(tag) for tag in payload.get("tags", []) if str(tag).strip()),
            created_at=str(payload.get("created_at") or utc_now_iso()),
            updated_at=str(payload.get("updated_at") or utc_now_iso()),
        )


class LocalMemoryStore:
    """JSON-backed local memory scoped to a single namespace under a root directory."""

    def __init__(self, root: Path, *, namespace: str = "agent") -> None:
        self.root = root
        self.namespace = validate_namespace(namespace)
        self.path = isolated_memory_path(root, self.namespace)
        # Keep the undo record a regular sibling even when the data lives in an NTFS named stream.
        self._undo = self.path.with_name("." + self.path.name.replace(":", "%3A") + ".undo")

    def write(self, key: str, value: str, *, tags: list[str] | tuple[str, ...] = ()) -> MemoryEntry:
        key = validate_key(key)
        note = _public_note(key, value, tags)
        with self._locked_payload() as (payload, before):
            entry = _put(payload["entries"], key, *note)
            self._save(payload, before)
            return entry

    def read(self, key: str) -> MemoryEntry | None:
        key = validate_key(key)
        payload = self._load()
        entry = payload["entries"].get(key)
        if not isinstance(entry, dict):
            return None
        return MemoryEntry.from_dict(entry)

    def list(self, *, tag: str | None = None) -> list[MemoryEntry]:
        return self._snapshot(tag)[1]

    def _snapshot(self, tag: str | None) -> tuple[int, list[MemoryEntry]]:
        tag_filter = validate_key(tag) if tag else None
        payload = self._load()
        entries = [
            MemoryEntry.from_dict(entry)
            for entry in payload["entries"].values()
            if isinstance(entry, dict)
        ]
        if tag_filter is not None:
            entries = [entry for entry in entries if tag_filter in entry.tags]
        return payload["revision"], sorted(entries, key=lambda entry: entry.key)

    def delete(self, key: str) -> bool:
        key = validate_key(key)
        with self._locked_payload() as (payload, before):
            if key not in payload["entries"]:
                return False
            del payload["entries"][key]
            self._save(payload, before)
            return True

    def apply(self, changes: dict[str, dict[str, Any] | None], *, expected_revision: int) -> dict[str, Any]:
        """Commit every edit against one observed namespace revision, or commit none."""
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("apply requires a nonnegative integer expected_revision")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("apply requires a nonempty changes object")
        edits = {}
        for key, change in changes.items():
            if not isinstance(key, str) or validate_key(key) != key:
                raise ValueError("invalid memory key in changes")
            if change is None:
                edits[key] = None
                continue
            if not isinstance(change, dict) or "value" not in change or change.keys() - {"value", "tags"}:
                raise ValueError("each edit must be null or a note containing value and optional tags")
            tags = change.get("tags", [])
            if not isinstance(tags, list) or not all(isinstance(tag, str) and validate_key(tag) == tag for tag in tags):
                raise ValueError("tags must be an array of memory identifiers")
            edits[key] = _public_note(key, change["value"], tags)

        with self._locked_payload() as (payload, before):
            if expected_revision != payload["revision"]:
                return {"status": "conflict", "revision": payload["revision"]}
            entries = payload["entries"]
            for key, note in edits.items():
                if note is None:
                    entries.pop(key, None)
                else:
                    _put(entries, key, *note)
            return {"status": "applied", "revision": self._save(payload, before)}

    def execute(
        self,
        action: MemoryAction,
        *,
        key: str | None = None,
        value: str | None = None,
        tags: list[str] | tuple[str, ...] = (),
        tag: str | None = None,
        expected_revision: int | None = None,
        changes: dict[str, dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Execute the local-memory tool action and return JSON-serializable data."""

        if action == "apply":
            if expected_revision is None or changes is None:
                raise ValueError("apply requires expected_revision and changes")
            return self.apply(changes, expected_revision=expected_revision)
        if expected_revision is not None or changes is not None:
            raise ValueError("expected_revision and changes require the apply action")
        if action == "write":
            if key is None or value is None:
                raise ValueError("write requires key and value")
            return {"entry": self.write(key, value, tags=tags).to_dict(), "status": "written"}
        if action == "read":
            if key is None:
                raise ValueError("read requires key")
            entry = self.read(key)
            return {"entry": entry.to_dict() if entry else None, "status": "found" if entry else "missing"}
        if action == "list":
            revision, entries = self._snapshot(tag)
            return {"entries": [entry.to_dict() for entry in entries], "status": "listed", "revision": revision}
        if action == "delete":
            if key is None:
                raise ValueError("delete requires key")
            return {"deleted": self.delete(key), "status": "deleted"}
        raise ValueError(f"unsupported memory action: {action}")

    def _load(self) -> dict[str, Any]:
        guard = self._undo.with_name(self._undo.name + ".guard")
        if not guard.exists():
            # A read-only legacy namespace needs no sidecar. A first writer creates the
            # permanent guard before touching the data, so retry if one arrived during the read.
            raw = _read_bytes(self.path)
            if not guard.exists():
                return self._decode(raw)
        with file_guard(self._undo, shared=True):
            raw = _read_bytes(self.path)
            previous = _read_bytes(self._undo)
            if previous is None:
                return self._decode(raw)
        # A writer exited before commit. A read-only client can still see the committed image.
        try:
            with self._locked_payload() as (payload, _):
                return payload
        except OSError:
            return self._decode(previous or None)

    def _decode(self, raw: bytes | None) -> dict[str, Any]:
        payload = {} if raw is None else json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"{self.path} must contain a JSON object")
        if not isinstance(payload.setdefault("entries", {}), dict):
            raise ValueError("memory entries must be an object")
        revision = payload.setdefault("revision", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError("invalid stored memory revision")
        payload["namespace"] = self.namespace
        payload["schema_version"] = 1
        return payload

    @contextmanager
    def _locked_payload(self) -> Iterator[tuple[dict[str, Any], bytes | None]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_guard(self._undo):
            before = _read_bytes(self.path)
            undo = _read_bytes(self._undo)
            payload = self._decode(before if undo is None else (undo or None))
            if undo is not None:
                if before != (undo or None):
                    before = undo or b"{}"
                    _write_bytes(self.path, before)
                self._undo.unlink()
            yield payload, before

    def _save(self, payload: dict[str, Any], before: bytes | None) -> int:
        """Commit on undo-record removal. In-place writes retain namespace permissions and named streams."""
        payload["revision"] += 1
        data = json_text(payload, ensure_ascii=True).replace("\n", os.linesep).encode("utf-8")
        staging = self._undo.with_suffix(".undo.next")
        staging.unlink(missing_ok=True)  # A previous process may have exited while preparing its undo record.
        try:
            with open(staging, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as record:
                record.write(before or b"")
                record.flush()
                os.fsync(record.fileno())
            replace_file(staging, self._undo)
        finally:
            staging.unlink(missing_ok=True)
        _write_bytes(self.path, data)
        self._undo.unlink()
        return payload["revision"]


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_bytes(path: Path, data: bytes) -> None:
    # O_TRUNC on the default NTFS stream can discard the file's other named streams.
    with open(path, "r+b", opener=lambda name, flags: os.open(name, flags | os.O_CREAT, 0o666)) as stream:
        stream.write(data)
        stream.truncate()
        stream.flush()
        os.fsync(stream.fileno())


def _public_note(key: str, value: str, tags: list[str] | tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    if not isinstance(value, str):
        raise ValueError("memory value must be a string")
    normalized = tuple(validate_key(str(tag)) for tag in tags if str(tag).strip())
    assert_public_memory_payload(key=key, value=value, tags=normalized)
    return value, normalized


def _put(entries: dict[str, Any], key: str, value: str, tags: tuple[str, ...]) -> MemoryEntry:
    now = utc_now_iso()
    created = entries.get(key, {}).get("created_at") or now
    entry = MemoryEntry(key=key, value=value, tags=tags, created_at=str(created), updated_at=now)
    entries[key] = entry.to_dict()
    return entry


def isolated_memory_path(root: Path, namespace: str) -> Path:
    root = root.resolve()
    path = (root / f"./{validate_namespace(namespace)}.json").resolve()
    try:
        path.relative_to(root)
    except ValueError as error:
        raise MemoryIsolationError(f"memory path escapes configured root: {path}") from error
    return path


def validate_namespace(value: str) -> str:
    namespace = str(value or "").strip()
    if not NAMESPACE_PATTERN.fullmatch(namespace):
        raise ValueError("memory namespace must be 1-64 chars of letters, digits, dot, colon, underscore, or hyphen")
    return namespace


def validate_key(value: str | None) -> str:
    key = str(value or "").strip()
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError("memory keys and tags must be 1-128 chars of letters, digits, dot, colon, underscore, or hyphen")
    return key


def assert_public_memory_payload(*, key: str, value: str, tags: tuple[str, ...]) -> None:
    checked = {"key": key, "tags": " ".join(tags), "value": value}
    findings = sorted({label for text in checked.values() for label, pattern in SECRET_PATTERNS if pattern.search(text)})
    if findings:
        raise MemoryPrivacyError(f"memory write rejected by privacy guard: {', '.join(findings)}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
