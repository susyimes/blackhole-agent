"""Persist Git worktree remove timeouts across reclamation passes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from blackhole_agent.file_guard import atomic_write_json

DEFERRAL_NAME = "worktree-remove-deferrals.json"
REMOVE_RETRY_COOLDOWN = timedelta(minutes=30)
REMOVE_RETRY_TIMEOUT_SECONDS = 60
OLDEST = datetime.min.replace(tzinfo=timezone.utc)


def load_deferrals(path: Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    records = payload.get("deferrals") if isinstance(payload, dict) else None
    if not isinstance(records, dict):
        return {}
    return {key: value for key, value in records.items() if key and isinstance(value, dict)}


def save_deferrals(path: Path, records: dict[str, dict[str, Any]]) -> None:
    # Reclamation already holds the shared GC guard while updating these records.
    atomic_write_json(path, {"schema_version": 1, "deferrals": records})


def retry_after(record: dict[str, Any]) -> datetime:
    try:
        recorded = record.get("retry_started_at") or record.get("recorded_at") or ""
        stamp = datetime.fromisoformat(str(recorded).replace("Z", "+00:00"))
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)) + REMOVE_RETRY_COOLDOWN
    except (ValueError, OverflowError):
        return OLDEST + REMOVE_RETRY_COOLDOWN
