"""Run ordinary Unbound commands against checkpointed turns, across an owner process exit."""

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from blackhole_agent import unbound
from blackhole_agent.mission_journal_bound import PENDING_TURN, checkpoint_turn


def saved_turn(root, name):
    # A finished decision awaiting journal publication exercises tick without a provider.
    path = root / name / "state.json"
    state = unbound.UnboundMission(
        1, name, "", "", str(root), str(root), name, "main",
        stage="execution", selection_checked=True, last_error="earlier diagnostic",
    )
    unbound.save_mission(path, state)
    unbound.append_jsonl(path.with_name("events.jsonl"), {"event": "mission.created", "mission_id": name})
    state.iteration = 1
    state.last_summary = f"{name} saved decision"
    state.last_error = ""
    record = {"iteration": 1, "effective_status": "complete" if name == "independent" else "blocked",
              "summary": state.last_summary, "commit_sha": "", "capability_delta": ""}
    checkpoint_turn(path, path.parent / "turns" / "0001" / PENDING_TURN, asdict(state), record)
    return path


def cli(state, *args):
    return subprocess.run(
        [sys.executable, "-m", "blackhole_agent.unbound", *args, "--state-path", str(state)],
        capture_output=True, timeout=20,
    ).returncode


def checkpoint_files(state):
    paths = (state, state.with_name("events.jsonl"), state.parent / "turns" / "0001" / PENDING_TURN)
    return [path.read_bytes() if path.exists() else None for path in paths]


def owner(state, independent):
    marker = state.with_name("turn.lock")
    displaced = marker.with_name("displaced-marker")
    with unbound.mission_turn_lock(state):
        checkpoint = checkpoint_files(state)
        with_marker = cli(state, "run", "--max-turns", "1")
        marker.rename(displaced)
        direct = cli(state, "tick")
        in_process = cli(state, "run", "--keep-controller-loaded", "--max-turns", "1")
        reloaded = cli(state, "run", "--max-turns", "1")
        intact = checkpoint_files(state) == checkpoint
        other = cli(independent, "run", "--max-turns", "1")
        # Restore the original marker, then skip every Python cleanup handler.
        displaced.rename(marker)
        print(json.dumps({"with_marker": with_marker, "contenders": [direct, in_process, reloaded],
                          "checkpoint_intact": intact, "independent_exit": other}), flush=True)
        os._exit(23)


def published(state):
    journal = state.with_name("events.jsonl")
    events = [json.loads(row)["event"] for row in journal.read_bytes().splitlines()] if journal.exists() else []
    saved = unbound.load_mission(state)
    return [saved.status, saved.iteration, saved.last_summary, events]


def observe(root):
    active, independent, legacy = (saved_turn(root, name) for name in ("active", "independent", "legacy"))
    child = subprocess.run([sys.executable, __file__, str(active), str(independent)], capture_output=True, timeout=90)
    if child.returncode != 23:
        return {"passed": False, "observed": {"owner_exit": child.returncode, "stderr": child.stderr[-600:].decode(errors="replace")}}
    observed = json.loads(child.stdout)
    observed["successor_exit"] = cli(active, "tick")
    observed["retry_exit"] = cli(active, "run", "--max-turns", "1")
    marker = legacy.with_name("turn.lock")
    marker.write_text(f"{os.getpid()}\n", encoding="ascii")
    before = checkpoint_files(legacy)
    observed["live_legacy_exit"] = cli(legacy, "tick")
    observed["live_legacy_intact"] = checkpoint_files(legacy) == before and marker.read_text().strip() == str(os.getpid())
    # Same live process, but this marker dates from before that process existed.
    os.utime(marker, (946684800, 946684800))
    observed["reused_pid_exit"] = cli(legacy, "tick")
    states = {path.parent.name: published(path) for path in (active, independent, legacy)}
    observed["published"] = states
    passed = (
        observed["with_marker"] == 75 and observed["contenders"] == [75, 75, 75] and observed["checkpoint_intact"]
        and observed["independent_exit"] == observed["successor_exit"] == observed["reused_pid_exit"] == 0
        and observed["live_legacy_exit"] == 75 and observed["live_legacy_intact"] and observed["retry_exit"] == 2
        and all(row == ["complete" if name == "independent" else "blocked", 1, f"{name} saved decision",
                        ["mission.created", "turn.completed"]] for name, row in states.items())
    )
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    if len(sys.argv) == 3:
        owner(Path(sys.argv[1]), Path(sys.argv[2]))
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="mission-turn-") as directory:
                result = observe(Path(directory))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(result))
