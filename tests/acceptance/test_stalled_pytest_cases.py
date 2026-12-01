# replay-input: uv.lock
"""Exercise worker loss and deadlines in a serial, parametrized pytest shard."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards

STEPS = ["before", "setup", "call", "call-fast", "teardown", "after"]
WORKLOAD = """import os, socket, subprocess, sys, time
from pathlib import Path
import pytest

mode = Path('../mode').read_text()

def mark(event):
    with Path('../visits').open('a') as trace:
        print(event, file=trace)

def interrupt(phase):
    if mode == 'healthy' or (mode in ('budget', 'brief') and phase != 'call'):
        return
    if phase == 'call' and mode in ('stall', 'exit'):
        script = ("import socket,time; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); "
                  "print(s.getsockname()[1], flush=True); time.sleep(30)")
        child = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE)
        with child.stdout as port:
            Path('../port').write_bytes(port.readline())
    if mode == 'exit':
        os._exit({'setup': 0, 'call': 17, 'teardown': 23}[phase])
    time.sleep(0.12 if mode == 'brief' else 30)
    mark('returned-' + phase)

@pytest.fixture
def gate(step):
    mark(step)
    if step == 'setup':
        interrupt(step)
    yield
    if step == 'teardown':
        interrupt(step)

@pytest.mark.parametrize('step', STEPS)
def test_job(step, gate):
    if step == 'call':
        interrupt(step)
    if step == 'call-fast' and mode in ('stall', 'exit'):
        with socket.socket() as check:
            check.bind(('127.0.0.1', int(Path('../port').read_bytes())))
        mark('port-released')
        assert False, 'ordinary assertion failure'
"""


def observe(root):
    repo, trace = root / "suite", root / "visits"
    tests = repo / "tests"
    tests.mkdir(parents=True)
    (tests / "test_jobs.py").write_text(WORKLOAD.replace("STEPS", repr(STEPS)), encoding="ascii")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_"))}
    env.update(PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    env.pop("BLACKHOLE_PYTEST_CASE_TIMEOUT", None)

    def run(mode, *flags, options="", deadline=30):
        (root / "mode").write_text(mode, encoding="ascii")
        trace.write_bytes(b"")
        command = [sys.executable, "-m", "blackhole_agent.suite_shards", "--repo", str(repo),
                   "--shards", "1", "--shard-timeout", str(deadline), *flags]
        proc = subprocess.run(command, env={**env, "PYTEST_ADDOPTS": options}, cwd=root, capture_output=True, timeout=45)
        shard = json.loads(proc.stdout)["shards"][0]
        return {"exit": proc.returncode, "status": shard["status"], "resumed": shard["resumed"],
                "visits": trace.read_text().splitlines(), "crashes": shard.get("crashed_cases", []),
                "timeouts": shard.get("timed_out_cases", []), "failures": shard.get("failed_cases", []),
                "at_deadline": shard.get("active_at_shard_timeout")}

    case_limit = ("--case-timeout", "1.5")
    stalled = run("stall", *case_limit)
    repaired_stall, cached_stall = run("healthy", *case_limit), run("healthy", *case_limit)
    budget = run("budget", options="-k [call]", deadline=6)
    brief = run("brief", "--case-timeout", "0.08", options="-x -k 'call'")
    fail_fast, crashed = run("exit", options="-x"), run("exit")
    repaired, cached = run("healthy"), run("healthy")

    def case(step, phase):
        return {"nodeid": f"tests/test_jobs.py::test_job[{step}]", "phase": phase}

    phases = [case(step, step) for step in ("setup", "call", "teardown")]
    exits = [{**row, "exit_code": code} for row, code in zip(phases, (0, 17, 23))]
    clean = dict(exit=0, status="passed", resumed=False, visits=STEPS, crashes=[], timeouts=[], failures=[],
                 at_deadline=None)
    reused = {**clean, "resumed": True, "visits": []}
    interrupted = {**clean, "exit": 1, "visits": [*STEPS[:4], "port-released", *STEPS[4:]],
                   "failures": [case("call-fast", "call")]}
    passed = (
        stalled == {**interrupted, "status": "timed_out", "timeouts": phases}
        and crashed == {**interrupted, "status": "error", "crashes": exits}
        and fail_fast == {**clean, "exit": 1, "status": "error", "visits": STEPS[:2], "crashes": exits[:1]}
        and budget == {**clean, "exit": 1, "status": "timed_out", "visits": ["call"], "at_deadline": phases[1]}
        and brief["exit"] == 1 and brief["status"] == "timed_out" and brief["timeouts"] == [phases[1]]
        and "call-fast" not in brief["visits"] and repaired == repaired_stall == clean and cached == cached_stall == reused
    )
    return {"passed": passed, "observed": {"crashed": crashed, "fail_fast": fail_fast, "repaired": repaired,
            "cached": cached, "stalled": stalled, "shard_deadline": budget, "brief_overrun": brief}}


def test_stalled_pytest_cases(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-pytest-cases-") as scratch:
        print(json.dumps(observe(Path(scratch))))
