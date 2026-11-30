"""Exercise login recovery with the real controller, its Git branch, and a durable wake."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent import unbound


def restore(repo: Path, output: Path, children: list[subprocess.Popen]) -> tuple[int, dict]:
    spawn = subprocess.Popen

    def track(*args, **kwargs):
        child = spawn(*args, **kwargs)
        children.append(child)
        return child

    # Let the real launcher run. Retain its handle because the baseline reports
    # success even for a process that is still exiting and holding Git files.
    with patch("blackhole_agent.loop_reboot_restore.subprocess.Popen", track):
        result = CliRunner().invoke(unbound.app, ["loop-restore", "--repo-path", str(repo), "--output-dir", str(output)])
    return result.exit_code, json.loads(result.stdout)


def read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def wait_for(path: Path, status: str, *, release: Path | None = None) -> dict:
    deadline = time.monotonic() + 5
    while True:
        state = read(path)
        if state["status"] == status and (release is None or not release.exists()):
            return state
        if time.monotonic() >= deadline:
            if release is not None:
                raise RuntimeError("Fixture controller did not release the loop")
            return state
        time.sleep(0.025)


def main() -> dict:
    with tempfile.TemporaryDirectory(prefix="accept-loop-restore-") as tmp:
        root = Path(tmp).resolve()
        repo = root / "repo"
        output = root / "checkpoint"
        workspace = root / "mission-worktree"
        # This repository deliberately has no branch named main.
        subprocess.run(["git", "init", "-q", "-b", "dispatch", str(repo)], check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                        "commit", "-qm", "base", "--allow-empty"], cwd=repo, check=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "fleet/recover", str(workspace)], cwd=repo, check=True)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        pending = workspace / "pending.txt"
        pending.write_bytes(b"unfinished work\n")

        now = datetime.now(timezone.utc)
        stamp = (now - timedelta(minutes=1)).isoformat()
        wake = (now + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        # Use a valid PID value the OS reports missing.
        pid = 1_000_001
        while unbound.pid_is_running(pid):
            pid += 2
        config = dict(kernel="cursor", model="grok-4.7-xhigh", profile="night shift", target_branch="dispatch",
                      branch_prefix="fleet", interval_seconds=900, timeout_seconds=1800, publish_remote="deployment")
        mission = unbound.UnboundMission(1, "unfinished", stamp, stamp, str(repo), str(workspace),
                                        "fleet/recover", config["target_branch"], last_milestone_head=head,
                                        kernel=config["kernel"], model=config["model"], profile=config["profile"],
                                        session_id="existing-session", session_started=True)
        mission_path = output / "missions" / mission.mission_id / "state.json"
        unbound.save_mission(mission_path, mission)
        before = mission_path.read_bytes()
        state_path = unbound.continuous_loop_state_path(repo, output)
        lock_path = unbound.continuous_loop_lock_path(repo, output)
        stop_path = unbound.continuous_loop_stop_path(repo, output)
        snapshot = dict(config, loop_id="previous-owner", pid=pid, created_at=stamp, status="sleeping",
                        next_wake_at=wake, current_mission_id=mission.mission_id, current_state_path=str(mission_path))
        unbound.save_continuous_loop_state(state_path, snapshot)
        children: list[subprocess.Popen] = []
        try:
            exit_code, result = restore(repo, output, children)
            state = wait_for(state_path, "sleeping") if result.get("started") else read(state_path)
            second_exit, second = restore(repo, output, children)
            events = [json.loads(line) for line in unbound.continuous_loop_events_path(repo, output)
                      .read_text(encoding="utf-8").splitlines()]
            checks = {
                "ready_owner": exit_code == 0 and result.get("started") is True
                and result.get("pid") == result.get("restored_pid") == state["pid"]
                and state["pid"] not in {pid, os.getpid()} and unbound.pid_is_running(state["pid"])
                and lock_path.read_text(encoding="utf-8").strip() == str(state["pid"]),
                "saved_settings": {key: state.get(key) for key in config} == config,
                "saved_wake": state["status"] == "sleeping" and state.get("next_wake_at") == wake
                and not any(row["event"] in {"continuous_loop.mission_creating", "continuous_loop.mission_returned"}
                            for row in events),
                "same_mission": state.get("current_state_path") == str(mission_path)
                and mission_path.read_bytes() == before and pending.read_bytes() == b"unfinished work\n",
                "one_owner": second_exit == 0 and second.get("restore_reason") == "live_owner"
                and sum(row["event"] == "continuous_loop.started" for row in events) == 1,
            }
        finally:
            state = read(state_path)
            if state["pid"] != pid and unbound.pid_is_running(state["pid"]):
                stop_path.touch()
                wait_for(state_path, "stopped", release=lock_path)

        snapshot["target_branch"] = "missing-branch"
        unbound.save_continuous_loop_state(state_path, snapshot)
        bad_exit, failed = restore(repo, output, children)
        for child in children:
            child.wait(timeout=5)
        preserved = read(state_path)
        checks["failed_start_preserves_orphan"] = (
            bad_exit == 1 and failed.get("restore_reason") == "start_failed" and failed.get("started") is False
            and preserved["status"] == "orphaned" and preserved["current_state_path"] == str(mission_path)
        )
        return checks


if __name__ == "__main__":
    checks = main()
    print(json.dumps({"passed": all(checks.values()), "observed": checks}, sort_keys=True))
