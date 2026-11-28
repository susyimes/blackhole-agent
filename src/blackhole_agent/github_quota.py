"""Server-advertised polling deadlines. The intake cursor lock serializes updates."""

import json
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Mapping

from blackhole_agent.file_guard import atomic_write_json


def _deadline(value: str, *, relative_to: datetime | None = None) -> datetime | None:
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = int(value)
            if relative_to is None:
                return datetime.fromtimestamp(seconds, timezone.utc)
            return relative_to + timedelta(seconds=seconds)
        if value and relative_to is not None:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OSError, OverflowError):
        pass
    return None


class GitHubQuota:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.deadlines: dict[str, float] = {}
        if path is not None:
            try:
                self.deadlines = json.loads(path.read_bytes())
            except FileNotFoundError:
                pass

    def retry_at(self, resource: str) -> float:
        return max(self.deadlines.get(resource, 0), self.deadlines.get("*", 0))

    def observe(self, resource: str, status: int, headers: Mapping[str, str], now: datetime) -> bool:
        """Checkpoint exhausted windows immediately. Return whether this response was a quota denial."""
        exhausted = headers.get("X-RateLimit-Remaining") == "0"
        limited = status == 429 or (status == 403 and (exhausted or "Retry-After" in headers))
        if status >= 400 and not limited:
            return False
        pauses = {}
        if exhausted:
            reset = _deadline(headers.get("X-RateLimit-Reset", ""))
            if reset is not None:
                pauses[resource] = reset
                reported = headers.get("X-RateLimit-Resource")
                if reported in {"search", "core"}:
                    pauses[reported] = reset
        if limited:
            retry = _deadline(headers.get("Retry-After", ""), relative_to=now)
            if retry is not None:
                pauses["*"] = retry
            elif not pauses:
                pauses[resource if exhausted else "*"] = now + timedelta(minutes=1)
        deadlines = self.deadlines.copy()
        for key, end in pauses.items():
            if end > now:
                deadlines[key] = max(end.timestamp(), deadlines.get(key, 0))
        if deadlines != self.deadlines:
            self.deadlines = {key: end for key, end in deadlines.items() if end > now.timestamp()}
            if self.path is not None:
                atomic_write_json(self.path, self.deadlines)
        return limited
