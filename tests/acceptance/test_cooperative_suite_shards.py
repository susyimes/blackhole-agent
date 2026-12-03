# replay-input: uv.lock
"""Observe two suite CLI processes running paid and unpaid invoice checks."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blackhole_agent import suite_shards
from blackhole_agent.process_capture import ProcessCancelled, run_captured_process


def observe(root):
    repo = root / "suite"
    tests = repo / "tests"
    tests.mkdir(parents=True)
    scratch = root / "tmp"
    scratch.mkdir()
    (root / "reject").touch()
    for name in ("paid", "unpaid"):
        (tests / f"test_{name}.py").write_text(f"""import time, uuid
from pathlib import Path

def test_invoice():
    trace = Path.cwd().parent
    (trace / f'{name}-{{uuid.uuid4().hex}}.visit').touch()
    deadline = time.monotonic() + 30
    while not (trace / 'release').exists():
        assert time.monotonic() < deadline, 'invoice fixture was never released'
        time.sleep(.04)
    assert '{name}' == 'paid' or not (trace / 'reject').exists()
""", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTEST_", "BLACKHOLE_PYTEST_"))}
    env.update(PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
    command = [sys.executable, "-m", "blackhole_agent.suite_shards", "--repo", str(repo), "--shards", "2",
               "--shard-timeout", "45"]

    def visits(before=()):
        return sorted(p.name.split("-")[0] for p in set(root.glob("*.visit")).difference(before))

    def wait_for_visits(before, count):
        deadline = time.monotonic() + 15
        while len(visits(before)) < count and time.monotonic() < deadline:
            time.sleep(.05)
        return visits(before)

    def run(*flags, cancel=None):
        proc = run_captured_process([*command, *flags], cwd=root, env=env, timeout=55, cancel_event=cancel)
        if not proc.stdout.strip():
            raise ValueError(proc.stderr[-600:])
        rows = json.loads(proc.stdout)["shards"]
        failing_rows = [row for row in rows if row["status"] == "failed"]
        if proc.returncode == 1 and not any("test_invoice" in row.get("output_tail", "") for row in failing_rows):
            raise ValueError("invoice failure was reported without its pytest diagnostic")
        return [proc.returncode, [row["status"] for row in rows],
                [case["nodeid"] for row in rows for case in row.get("failed_cases", [])]]

    def overlap(*flags, interrupt=False):
        before = set(root.glob("*.visit"))
        release = root / "release"
        release.unlink(missing_ok=True)
        stop = threading.Event()
        with ThreadPoolExecutor(max_workers=2) as callers:
            first = callers.submit(run, *flags, cancel=stop)
            wait_for_visits(before, 1)
            second = callers.submit(run, *flags)
            active = wait_for_visits(before, 2)
            try:
                if interrupt:
                    stop.set()
                    first.result()
                    raise ValueError("invoice suite caller exited before cancellation")
            except ProcessCancelled:
                pass
            finally:
                release.touch()
            reports = [second.result()] if interrupt else [first.result(), second.result()]
        return active, visits(before), reports

    active, executed, pair = overlap()
    (root / "reject").unlink()
    retry = run()
    after_retry = visits()
    cached = run()
    after_cache = visits()
    fresh = run("--no-resume")
    after_fresh = visits()
    takeover = overlap("--ledger", str(root / "takeover.json"), interrupt=True)
    healthy = [0, ["passed", "passed"], []]
    failed = [1, ["passed", "failed"], ["tests/test_unpaid.py::test_invoice"]]
    return {"passed": (active == executed == ["paid", "unpaid"] and pair == [failed, failed]
                       and retry == cached == fresh == healthy and after_retry == after_cache == ["paid", "unpaid", "unpaid"]
                       and after_fresh == ["paid", "paid", "unpaid", "unpaid", "unpaid"]
                       and takeover == (active, ["paid", "paid", "unpaid"], [healthy])),
            "observed": dict(active_before_release=active, concurrent_executions=executed, concurrent_reports=pair,
                             retry=retry, visits_after_retry=after_retry, visits_after_cached_run=after_cache,
                             forced_run=fresh, visits_after_forced_run=after_fresh, owner_interruption=takeover)}


def test_overlapping_suites(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-cooperative-shards-") as directory:
        try:
            outcome = observe(Path(directory))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            outcome = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(outcome))
