"""Read a Codex usage refusal and resolve its displayed local time at failure."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

_RESET = re.compile(r"\btry again at (1[0-2]|0?[1-9]):([0-5][0-9])\s+([AP]M)\.?$", re.IGNORECASE)


def _error_message(stdout: str, stderr: str) -> str:
    last_error = ""
    for line in reversed(stdout.splitlines()):
        if not line.lstrip().startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.failed":
            error = event.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                return error["message"].strip()
            break
        if kind in ("turn.started", "turn.completed"):
            break
        if kind == "error" and not last_error and isinstance(event.get("message"), str):
            last_error = event["message"].strip()
    for line in reversed(stderr.splitlines()):
        prefix, _, message = line.strip().partition(":")
        if prefix.upper() == "ERROR":
            return message.strip()
    return last_error


def codex_usage_limit(stdout: str, stderr: str, *, now: datetime | None = None) -> tuple[str, int | None]:
    """Return the CLI's own refusal and, when specified, its UTC reset timestamp."""
    message = _error_message(stdout, stderr)
    if not message.replace("’", "'").startswith("You've hit your usage limit."):
        return "", None
    match = _RESET.search(message)
    if not match:
        return message, None
    hour_text, minute, period = match.groups()
    hour = int(hour_text) % 12 + (12 if period.upper() == "PM" else 0)
    moment = now or datetime.now(timezone.utc)
    stamp = (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
    local = datetime.fromtimestamp(stamp)
    wall = local.replace(hour=hour, minute=int(minute), second=0, microsecond=0)
    for day in (wall, wall + timedelta(days=1)):
        # Resolve each wall time using that date's host offset, including either fold at a DST change.
        candidates = sorted({int(day.replace(fold=fold).timestamp()) for fold in (0, 1)})
        valid = [epoch for epoch in candidates if datetime.fromtimestamp(epoch) == day]
        if not valid and day >= local:
            break
        for epoch in valid:
            if epoch > stamp:
                return message, epoch
            if stamp < epoch + 60:
                # A fresh refusal within the displayed minute may hide seconds.
                return message, epoch + 60
    return message, None
