# replay-input: uv.lock
"""Run independent cases after two modules interrupt the same pytest collection."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


def run_shard(repo, *flags, options="", deadline=15):
    visits = repo.parent / "visits"
    visits.write_bytes(b"")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_", "BLACKHOLE_PYTEST_"))}
    env.update(PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               PYTEST_ADDOPTS=options, BLACKHOLE_PYTEST_COLLECTION_TIMEOUT="1")
    command = [sys.executable, "-m", "blackhole_agent.suite_shards", "--repo", str(repo), "--shards", "1",
               "--no-balance", "--shard-timeout", str(deadline), *flags]
    proc = subprocess.run(command, cwd=repo.parent, env=env, capture_output=True, timeout=deadline + 20)
    return proc.returncode, json.loads(proc.stdout)["shards"][0], visits.read_text().splitlines()


def observe(root):
    repo = root / "suite"
    tests = repo / "tests"
    tests.mkdir(parents=True)
    faults = {"a_exit": "import os\nos._exit(23)", "b_pass": "", "c_stuck": "import threading\nthreading.Event().wait()",
              "d_fail": ""}

    def write_suite(broken):
        for name, fault in faults.items():
            source = f"""from pathlib import Path
{fault if broken else ""}

def test_run():
    with Path('../visits').open('a') as log:
        print({name!r}, file=log)
    assert {not (broken and name == "d_fail")}
"""
            (tests / f"test_{name}.py").write_text(source, encoding="utf-8")

    def run(options=""):
        code, shard, visits = run_shard(repo, options=options)
        return {"exit": code, "status": shard["status"], "resumed": shard["resumed"],
                "visits": visits, "interruptions": shard.get("collection_interruptions", []),
                "failures": shard.get("failed_cases", [])}

    write_suite(True)
    interrupted, fail_fast = run(), run("-x")
    write_suite(False)
    repaired, cached = run(), run()
    crash = {"file": "tests/test_a_exit.py", "reason": "worker_exit", "exit_code": 23}
    hang = {"file": "tests/test_c_stuck.py", "reason": "timed_out"}
    healthy = {"exit": 0, "status": "passed", "resumed": False, "visits": list(faults), "interruptions": [], "failures": []}
    passed = (interrupted["exit"] == 1 and not interrupted["resumed"] and interrupted["visits"] == ["b_pass", "d_fail"]
              and interrupted["interruptions"] == [crash, hang]
              and interrupted["failures"] == [{"nodeid": "tests/test_d_fail.py::test_run", "phase": "call"}]
              and fail_fast["exit"] == 1 and fail_fast["interruptions"] == [crash] and not fail_fast["visits"]
              and repaired == healthy and cached == {**healthy, "resumed": True, "visits": []})
    return {"passed": passed, "observed": dict(interrupted=interrupted, fail_fast=fail_fast, repaired=repaired, cached=cached)}


def test_recollection_preserves_case_positions(tmp_path):
    repo = tmp_path / "suite"
    tests = repo / "tests"
    tests.mkdir(parents=True)
    record = "from pathlib import Path\ndef log(name):\n    with Path('../visits').open('a') as f: print(name, file=f)\n"
    (tests / "test_first.py").write_text(record + """
def test_before(): log('before')
def test_exit():
    log('exit')
    Path('../worker_lost').touch()
    import os
    os._exit(11)
""", encoding="ascii")
    (tests / "test_middle.py").write_text(record + """
import os
if Path('../worker_lost').exists(): os._exit(0)
def test_middle(): log('middle')
""", encoding="ascii")
    (tests / "test_tail.py").write_text(record + "def test_after(): log('after')\n", encoding="ascii")
    code, shard, visits = run_shard(repo, options="--rootdir=tests --maxfail=3")
    assert code == 1 and visits == ["before", "exit", "after"]
    assert shard["crashed_cases"] == [{"nodeid": "test_first.py::test_exit", "phase": "call", "exit_code": 11}]
    assert shard["collection_interruptions"] == [{"file": "tests/test_middle.py", "reason": "worker_exit", "exit_code": 0}]


def test_global_deadline_during_class_collection(tmp_path):
    tests = tmp_path / "suite" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_jobs.py").write_text("""
import threading
class TestJobs:
    def pytest_generate_tests(self, metafunc):
        threading.Event().wait()
    def test_one(self): pass
""", encoding="ascii")
    code, shard, visits = run_shard(tests.parent, "--collection-timeout", "30", deadline=5)
    assert code == 1 and not visits and shard["status"] == "timed_out"
    assert shard["active_at_shard_timeout"] == {"nodeid": "tests/test_jobs.py", "phase": "collection"}
    assert shard["collection_interruptions"] == []


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="pytest-collection-") as scratch:
        print(json.dumps(observe(Path(scratch))))
