"""Exercise the continuous loop against a worker that exits before and after a checkpoint."""

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.unbound import (
    UnboundMission,
    continuous_loop_events_path,
    run_continuous_loop,
    save_mission,
)

WORKER = """\
import json, os, sys
from pathlib import Path

state_path = Path(sys.argv[-1])
attempts = state_path.with_name('starts.txt')
with attempts.open('a', encoding='utf-8') as log:
    log.write('start\\n')
attempt = len(attempts.read_text(encoding='utf-8').splitlines())
if attempt == 1:
    sys.stderr.buffer.write(b'x' * 6000 + '\\ncheckout refresh failed: \\ud55c\\n'.encode('utf-8'))
    sys.exit(1)
if attempt == 2:
    os._exit(17)
state = json.loads(state_path.read_bytes())
state.update(status='complete', iteration=1, last_error='')
state_path.write_text(json.dumps(state), encoding='utf-8')
raise RuntimeError('console failed after checkpoint')
"""


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def exercise(root):
    subprocess.run(["git", "init", "-qb", "main"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
                    "commit", "--allow-empty", "-qm", "base"], cwd=root, check=True)
    worker = root / "src" / "blackhole_agent" / "unbound.py"
    worker.parent.mkdir(parents=True)
    worker.with_name("__init__.py").touch()
    worker.write_text(WORKER, encoding="utf-8")
    state_path = root / ".blackhole-agent" / "unbound" / "missions" / "worker-probe" / "state.json"
    save_mission(state_path, UnboundMission(1, "worker-probe", "", "", str(root), str(root), "worker-probe", "main"))

    run_continuous_loop(repo_path=root, max_missions=1, worktree_gc=False, resume_latest=False,
                        mission_creator=lambda **_: state_path, interval_waiter=lambda *_: False)
    loop = [row for row in events(continuous_loop_events_path(root)) if row["event"] == "continuous_loop.mission_returned"]
    crashes = [row for row in events(state_path.with_name("events.jsonl")) if row["event"] == "turn.worker_failed"]
    return {
        "returns": [[row["mission_id"], row["mission_status"], row["exit_code"]] for row in loop],
        "loop_diagnostics": [row["error"].splitlines()[-1:] for row in loop],
        "worker_failures": [[row["iteration"], row["exit_code"], row["checkpoint_status"],
                             row["checkpoint_iteration"]] for row in crashes],
        "terminal_diagnostic": bool(crashes and "console failed after checkpoint" in crashes[-1]["error"]),
        "bounded_diagnostics": bool(crashes and max(len(row["error"]) for row in crashes) <= 4096),
    }


def passed(observed):
    return observed == {
        "returns": [["worker-probe", "active", 1], ["worker-probe", "active", 17], ["worker-probe", "complete", 0]],
        "loop_diagnostics": [["checkout refresh failed: \ud55c"], ["Unbound turn worker exited with code 17"], []],
        "worker_failures": [[1, 1, "active", 0], [1, 17, "active", 0], [1, 1, "complete", 1]],
        "terminal_diagnostic": True,
        "bounded_diagnostics": True,
    }


def test_worker_exit(tmp_path):
    observed = exercise(tmp_path)
    assert passed(observed), observed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-worker-probe-") as directory:
        observed = exercise(Path(directory))
    print(json.dumps({"passed": passed(observed), "observed": observed}))
