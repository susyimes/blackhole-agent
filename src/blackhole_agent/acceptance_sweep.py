"""Sweep standalone acceptance scripts against the requested checkout.

Run each tests/acceptance script in a fresh process with its own durable state.
Legacy probes can call sys.exit at module scope. Each prints a JSON verdict
with boolean ``passed`` and nonempty ``observed``.
``python -m blackhole_agent.acceptance_sweep [--repo PATH] [--probe NAME ...]``
exits zero when every selected script exits zero with a valid met or unmet verdict.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Sequence

from blackhole_agent.behavior_acceptance import observe_outcome_probe

DEFAULT_PROBE_TIMEOUT = 300


def iter_acceptance_probes(repo_root: Path) -> list[Path]:
    """Return the standalone probe scripts of the repository, sorted."""

    return sorted((Path(repo_root) / "tests" / "acceptance").glob("test_*.py"))


def run_probe(probe: Path, *, timeout: float = DEFAULT_PROBE_TIMEOUT, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run one probe in a fresh subprocess and adjudicate its verdict."""

    started = time.monotonic()
    script = probe.absolute()
    repo = script.parent.parent.parent if script.parent.name == "acceptance" else None
    receipt = observe_outcome_probe(
        repo / "src" if repo else None, script, cwd=repo or Path.cwd(), env=env, timeout=timeout,
    )
    verdict = receipt.get("outcome", {})
    record = {
        "path": str(probe), "status": receipt["status"], "exit_code": receipt["exit_code"],
        "timed_out": receipt["status"] == "timed_out",
        "passed": verdict.get("passed"), "observed": verdict.get("observed"), "error": receipt.get("error", ""),
        "duration_seconds": round(time.monotonic() - started, 3),
    }
    if record["error"]:
        record.update(stdout_tail=receipt["stdout_tail"], stderr_tail=receipt["stderr_tail"])
    return record


def sweep_acceptance_probes(
    repo_root: Path,
    *,
    timeout: int = DEFAULT_PROBE_TIMEOUT,
    only: Sequence[str] | None = None,
    observe: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run every selected probe and return an aggregate machine-readable report."""

    probes = iter_acceptance_probes(Path(repo_root))
    if only:
        wanted = {Path(name).stem for name in only}
        probes = [probe for probe in probes if probe.stem in wanted]
    records = []
    observer = observe or run_probe
    for probe in probes:
        with tempfile.TemporaryDirectory(prefix="blackhole-acceptance-sweep-") as overlay:
            records.append(observer(probe, timeout=timeout, env={**os.environ, "BLACKHOLE_DURABLE_ROOT": overlay}))
    counts = Counter(record["status"] for record in records)
    return {
        "total": len(records),
        "executed": sum(record["exit_code"] is not None for record in records),
        "ok": bool(records) and counts["met"] + counts["unmet"] == len(records),
        **{status: counts[status] for status in ("met", "unmet", "crashed", "timed_out", "invalid")},
        "probes": records,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sweep standalone acceptance probes and aggregate verdicts.")
    parser.add_argument("--repo", default=".", help="repository root containing tests/acceptance")
    parser.add_argument("--timeout", type=int, default=DEFAULT_PROBE_TIMEOUT, help="per-probe timeout in seconds")
    parser.add_argument("--probe", action="append", default=[], help="restrict to named probe(s); repeatable")
    args = parser.parse_args(argv)
    report = sweep_acceptance_probes(Path(args.repo), timeout=args.timeout, only=args.probe or None)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
