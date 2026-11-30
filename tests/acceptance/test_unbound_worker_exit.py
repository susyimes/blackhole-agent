"""Exercise worker exit diagnostics and Windows controller loss during a turn."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def worker(state_path):
    interrupted = state_path.parent.name == "interrupted"
    if interrupted:
        marker = Path("worker.pid")
        if not marker.exists():
            marker.write_text(str(os.getpid()), encoding="ascii")
            subprocess.Popen([sys.executable, __file__, "writer"])
            time.sleep(16)
    else:
        attempts = state_path.with_name("starts.txt")
        attempt = int(attempts.read_text(encoding="ascii")) + 1 if attempts.exists() else 1
        attempts.write_text(str(attempt), encoding="ascii")
        if attempt == 1:
            sys.stderr.buffer.write(b"x" * 6000 + "\ncheckout refresh failed: \ud55c\n".encode("utf-8"))
            raise SystemExit(1)
        if attempt == 2:
            os._exit(17)
    state = json.loads(state_path.read_bytes())
    state.update(status="complete", iteration=1, last_error="")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if not interrupted:
        raise RuntimeError("console failed after checkpoint")


def workspace(root, mission):
    from blackhole_agent.unbound import UnboundMission, save_mission

    module = root / "src" / "blackhole_agent" / "unbound.py"
    module.parent.mkdir(parents=True)
    module.with_name("__init__.py").touch()
    module.write_text(f"import runpy\nrunpy.run_path({__file__!r}, run_name='__main__')\n", encoding="utf-8")
    state = root / ".blackhole-agent" / "unbound" / "missions" / mission / "state.json"
    save_mission(state, UnboundMission(1, mission, "", "", str(root), str(root), mission, "main"))
    return state


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def exercise(root):
    from blackhole_agent.unbound import continuous_loop_events_path, run_continuous_loop

    subprocess.run(["git", "init", "-qb", "main"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
                    "commit", "--allow-empty", "-qm", "base"], cwd=root, check=True)
    state_path = workspace(root, "worker-probe")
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


def writer():
    Path("writer.tmp").write_text(str(os.getpid()), encoding="ascii")
    Path("writer.tmp").replace("writer.pid")
    for _ in range(800):
        if Path("allow-write").exists():
            Path("late-write").touch()
        time.sleep(0.02)


def controller_loss(root):
    from blackhole_agent.process_lifetime import pid_is_running

    state = workspace(root, "interrupted")
    owner = root / "owner.pid"
    command = [sys.executable, __file__, "controller", str(state), str(owner)]
    controller = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    workers = [root / name for name in ("worker.pid", "writer.pid")]
    try:
        deadline = time.monotonic() + 10
        while not workers[1].exists() and time.monotonic() < deadline and controller.poll() is None:
            time.sleep(0.02)
        if not workers[1].exists():
            return {"worker_started": False}
        worker_pid, writer_pid = [int(path.read_text(encoding="ascii")) for path in workers]
        deadline = time.monotonic() + 3
        os.kill(int(owner.read_text(encoding="ascii")), signal.SIGTERM)
        controller.wait(timeout=3)
        while (pid_is_running(worker_pid) or pid_is_running(writer_pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        worker_stopped = not pid_is_running(worker_pid)
        descendant_stopped = not pid_is_running(writer_pid)
        (root / "allow-write").touch()
        successor = subprocess.run(command, capture_output=True, timeout=10)
        checkpoint = json.loads(state.read_bytes())
        return {"worker_started": True, "worker_stopped": worker_stopped, "descendant_stopped": descendant_stopped,
                "late_checkout_write": (root / "late-write").exists(),
                "successor_exit": successor.returncode, "checkpoint": [checkpoint["status"], checkpoint["iteration"]]}
    finally:
        if controller.poll() is None:
            controller.kill()
        controller.wait(timeout=5)
        for marker in workers:
            if marker.exists() and (pid := int(marker.read_text(encoding="ascii"))) and pid_is_running(pid):
                os.kill(pid, signal.SIGTERM)


def recovered(observed):
    return observed == {"worker_started": True, "worker_stopped": True, "descendant_stopped": True,
                        "late_checkout_write": False, "successor_exit": 0, "checkpoint": ["complete", 1]}


if __name__ == "__main__":
    mode = sys.argv[1:2]
    if mode == ["tick"]:
        worker(Path(sys.argv[-1]))
    elif mode == ["writer"]:
        writer()
    elif mode == ["controller"]:
        from blackhole_agent.unbound import run_mission_loop

        Path(sys.argv[3]).write_text(str(os.getpid()), encoding="ascii")
        raise SystemExit(run_mission_loop(Path(sys.argv[2])))
    else:
        with tempfile.TemporaryDirectory(prefix="bh-worker-probe-") as directory:
            root = Path(directory)
            observed = exercise(root)
            interrupted = controller_loss(root / "interrupted") if os.name == "nt" else {"platform": os.name}
        print(json.dumps({"passed": passed(observed) and (os.name != "nt" or recovered(interrupted)),
                          "observed": {"worker_exits": observed, "controller_loss": interrupted}}))
