"""Rank goal programs using recent execution costs and failures from the root's JSONL journal.

Writers preserve interrupted appends and start the next observation on its own line.
Readers work back from EOF until they have enough valid observations to rank the routes.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections import deque
from datetime import datetime, timezone
from functools import partial
from heapq import nsmallest
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator, Mapping, Sequence

from blackhole_agent.file_guard import file_guard

SCHEMA_VERSION = 1
JOURNAL_RELATIVE = Path(".blackhole-agent") / "invocation-history.jsonl"
DEFAULT_STATS_RECORD_LIMIT = 5000
_READ_BLOCK_BYTES = 64 * 1024
MAX_ERROR_CHARS = 200


def journal_path(root: Path) -> Path:
    return Path(root).resolve() / JOURNAL_RELATIVE


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def record_invocation(
    root: Path,
    capability_id: str,
    *,
    duration_ms: float,
    ok: bool,
    error: str | None = None,
) -> None:
    """Append one execution record; evidence collection never breaks service."""

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "capability_id": capability_id,
        "duration_ms": round(max(float(duration_ms), 0.0), 3),
        "ok": bool(ok),
        "at": _utc_now_iso(),
    }
    if error:
        record["error"] = str(error)[:MAX_ERROR_CHARS]
    line = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    try:
        path = journal_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_guard(path), path.open("a+b") as handle:
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    line = b"\n" + line
            handle.write(line)
    except OSError:
        pass


def _reverse_lines(stream: BinaryIO) -> Iterator[bytes]:
    """Read backwards from the opening length. Join fragments only across block boundaries."""
    offset = stream.seek(0, os.SEEK_END)
    fragments: deque[bytes] = deque()
    while offset:
        size = min(offset, _READ_BLOCK_BYTES)
        offset -= size
        stream.seek(offset)
        # Both CR and LF terminate a JSON line. An empty line between CR and LF is harmless.
        pieces = stream.read(size).replace(b"\r", b"\n").split(b"\n")
        fragments.appendleft(pieces[-1])
        if len(pieces) > 1:
            yield b"".join(fragments)
            yield from reversed(pieces[1:-1])
            fragments = deque([pieces[0]])
    if fragments:
        yield b"".join(fragments)


def load_records(root: Path, *, record_limit: int = DEFAULT_STATS_RECORD_LIMIT) -> list[dict[str, Any]]:
    """Return the newest valid observations in chronological order."""
    limit = max(int(record_limit), 1)
    records = []
    try:
        with journal_path(root).open("rb") as handle:
            for line in _reverse_lines(handle):
                if not line:
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if not (
                    isinstance(record, dict)
                    and isinstance(record.get("capability_id"), str)
                    and isinstance(record.get("ok"), bool)
                ):
                    continue
                duration = record.get("duration_ms")
                if type(duration) not in (int, float) or not 0 <= duration <= sys.float_info.max:
                    continue
                records.append(record)
                if len(records) == limit:
                    break
    except OSError:
        return []
    records.reverse()
    return records


def load_capability_stats(
    root: Path, *, record_limit: int = DEFAULT_STATS_RECORD_LIMIT
) -> dict[str, dict[str, Any]]:
    """Fold the journal tail into per-capability measured aggregates."""

    aggregates: dict[str, dict[str, Any]] = {}
    for record in load_records(root, record_limit=record_limit):
        stats = aggregates.setdefault(
            record["capability_id"],
            {"invocations": 0, "failures": 0, "total_duration_ms": 0.0, "last_ok": None},
        )
        stats["invocations"] += 1
        stats["failures"] += 0 if record["ok"] else 1
        stats["total_duration_ms"] += float(record["duration_ms"])
        stats["last_ok"] = record["ok"]
    for stats in aggregates.values():
        invocations = stats["invocations"]
        stats["mean_duration_ms"] = (
            round(stats["total_duration_ms"] / invocations, 3) if invocations else 0.0
        )
        del stats["total_duration_ms"]
    return aggregates


def program_rank_key(
    program: Sequence[str], stats: Mapping[str, Mapping[str, Any]]
) -> tuple[Any, ...]:
    """Deterministic ranking: fewest recorded failures, then lowest recorded
    mean duration, then most measured steps, then lexicographic order.

    With an empty stats mapping every program ranks by ``tuple(program)``
    alone — exactly the planner's previous deterministic order, so evidence
    ranking never changes behavior where no evidence exists.
    """

    failures = sum(int(stats.get(cid, {}).get("failures", 0)) for cid in program)
    duration = sum(float(stats.get(cid, {}).get("mean_duration_ms", 0.0)) for cid in program)
    measured = sum(1 for cid in program if cid in stats)
    return (failures, round(duration, 3), -measured, tuple(program))


def rank_programs(
    programs: Iterable[Sequence[str]], stats: Mapping[str, Mapping[str, Any]], *, limit: int | None = None,
) -> list[list[str]]:
    """Return the best programs from the whole selection, in evidence order."""
    candidates = map(tuple, programs)
    key = partial(program_rank_key, stats=stats) if stats else None
    best = sorted(candidates, key=key) if limit is None else nsmallest(limit, candidates, key=key)
    return [list(program) for program in best]


def plan_evidence(
    ranked_programs: Sequence[Sequence[str]],
    stats: Mapping[str, Mapping[str, Any]],
    *,
    selected: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Render the auditable ranking trace included in solve responses."""

    ranking = []
    for program in ranked_programs:
        steps = []
        for cid in program:
            entry = stats.get(cid)
            steps.append(
                {
                    "capability_id": cid,
                    "recorded_invocations": int(entry.get("invocations", 0)) if entry else 0,
                    "recorded_failures": int(entry.get("failures", 0)) if entry else 0,
                    "mean_duration_ms": float(entry.get("mean_duration_ms", 0.0)) if entry else 0.0,
                    "measured": entry is not None,
                }
            )
        ranking.append({"program": list(program), "steps": steps})
    return {
        "schema_version": SCHEMA_VERSION,
        "policy": (
            "shortest programs, then fewest recorded failures, lowest sum of mean step durations, "
            "most measured steps, and lexicographic program order"
        ),
        "candidates_considered": len(ranked_programs),
        "selected": list(selected) if selected is not None else None,
        "ranking": ranking,
    }


def monotonic_ms() -> float:
    return time.perf_counter() * 1000.0
