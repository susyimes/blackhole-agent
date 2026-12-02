"""Resize a real file during mission admission without changing its directory entry."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import storage_budget as budget
from blackhole_agent.unbound import create_mission

PAYLOAD = b"x" * 131072
MARGIN = 65536


def observe(root, case):
    repo, temp, home, destination = (root / name for name in ("repo", "temp", "home", "destination"))
    direct = case == "standalone_grow"
    owned = temp / ("bh-live.log" if direct else "bh-live")
    log = owned if direct else owned / "build.log"
    trigger = home / ".grok/sessions/blackhole-agent-observer" if direct else owned / "after-log"
    repo.mkdir(parents=True)
    trigger.mkdir(parents=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    initial_size = 2 * MARGIN if case == "shrink" else 16
    log.write_bytes(b"o" * initial_size)
    (repo / "artifact").write_bytes(PAYLOAD)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init", "-qb", "main")
    git("add", "artifact")
    git("-c", "user.name=Probe", "-c", "user.email=probe@example.invalid", "commit", "-qm", "fixture")
    head = git("rev-parse", "HEAD")
    used = budget.measure_roots([repo, owned])["logical_bytes"]
    cap = used + len(PAYLOAD) + MARGIN - (initial_size if case == "shrink" else 0)
    reclaim = budget.reclaim_supervisor_evolution_checkouts
    active = False
    writes = 0

    def arm(*args, **kwargs):
        nonlocal active
        result = reclaim(*args, **kwargs)
        active = True  # Start the writer after reclamation, during the final admission scan.
        return result

    def write_during_walk(event, args):
        nonlocal writes
        if not active or event != "os.scandir" or args[0] not in (trigger, str(trigger)):
            return
        if case == "stable" or (writes and case not in {"churn", "same_size"}):
            return
        if case == "same_size":
            writer.seek(0)
            writer.write(b"n" if writes % 2 else b"o")
        elif case == "shrink":
            writer.truncate(16)
        else:
            size = MARGIN // 2 if case == "fits" else 2 * MARGIN + writes
            current = writer.seek(0, os.SEEK_END)
            writer.write(b"n" * (size - current))
        writer.flush()
        writes += 1

    sys.addaudithook(write_during_walk)
    try:
        with (
            log.open("r+b") as writer,
            patch.dict(os.environ, TEMP=str(temp), TMP=str(temp)),
            patch.object(Path, "home", return_value=home),
            patch.multiple(budget, CAP_BYTES=cap, PREVENTIVE_BYTES=cap, LOADED_CONTROLLER_SHA=head,
                           reclaim_supervisor_evolution_checkouts=arm),
        ):
            try:
                create_mission(repo_path=repo, worktree_parent=destination, kernel_resolver=lambda kernel: (kernel, {}))
            except budget.StorageBudgetRefusal:
                pass
    finally:
        active = False
    report = json.loads((repo / ".blackhole-agent/unbound/storage-budget.json").read_bytes())
    measurement, expansion = report["measurement_after"], report["expansion"]
    billed = [row["logical_bytes"] for row in measurement["roots"] if Path(row["root"]) == owned]
    actual = log.stat().st_size
    reason = expansion["reason"]
    checkout = any(path.read_bytes() == PAYLOAD for path in destination.glob("*/artifact"))
    branches = len(git("branch", "--list", "unbound/*").splitlines())
    admitted = case in {"stable", "same_size", "fits", "shrink"}
    expected = "within_cap" if admitted else "measurement_incomplete" if case == "churn" else "would_cross_cap"
    passed = (reason == expected and checkout == destination.exists() == admitted and branches == int(admitted)
              and measurement["complete"] == (case != "churn") and (case != "churn" or not expansion["cap_satisfied"])
              and (case == "churn" or billed == [actual]) and bool(writes) == (case != "stable"))
    return passed, {"reason": reason, "billed": billed, "actual": actual, "writes": writes, "checkout": checkout}


def main():
    cases = ("stable", "same_size", "fits", "grow", "shrink", "standalone_grow", "churn")
    with tempfile.TemporaryDirectory(prefix="bh-size-observation-") as directory:
        results = {case: observe(Path(directory) / case, case) for case in cases}
    print(json.dumps({"passed": all(ok for ok, _ in results.values()),
                      "observed": {case: result for case, (_, result) in results.items()}}))


if __name__ == "__main__":
    main()
