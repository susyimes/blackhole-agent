"""Replay the orphaned first turn whose Grok transcript outlived the controller."""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from blackhole_agent.unbound import UnboundMission, invoke_kernel_turn, load_mission, save_mission


def observe(root):
    home, workspace = root / "grok", root / "mission worktree"
    workspace.mkdir()
    session_id = str(uuid4())
    state = UnboundMission(1, "interrupted", "", "", str(root), str(workspace), "", "", session_id=session_id)
    state_path = root / "state.json"
    save_mission(state_path, state)
    saved_reply = "Recovered the prior conversation."

    def seed(cwd, owner):
        session = home / "sessions" / quote(str(cwd), safe="") / session_id
        session.mkdir(parents=True, exist_ok=True)
        info = {"id": owner, "cwd": str(cwd)}
        (session / "summary.json").write_text(json.dumps({"info": info}), encoding="utf-8")
        (session / "updates.jsonl").write_text(json.dumps({"method": "session/update", "params": {
            "sessionId": owner, "update": {"sessionUpdate": "agent_message_chunk",
                                           "content": {"type": "text", "text": saved_reply}},
        }}) + "\n", encoding="utf-8")
        return session

    seed(root / "other worktree", session_id)
    observed = {}

    def launch(label, occupied=False):
        def runner(command, **_):
            flag = "--resume" if "--resume" in command else "--session-id"
            target = command[command.index(flag) + 1]
            observed[label] = {"flag": flag, "same_id": target == session_id}
            if occupied and flag != "--resume":
                return subprocess.CompletedProcess(command, 1, "", f"Error: Session ID {target} is already in use.")
            text = "New conversation."
            if flag == "--resume":
                cwd = command[command.index("--cwd") + 1]
                update = home / "sessions" / quote(cwd, safe="") / target / "updates.jsonl"
                if update.is_file() and update.stat().st_size:
                    text = json.loads(update.read_text(encoding="utf-8"))["params"]["update"]["content"]["text"]
            return subprocess.CompletedProcess(command, 0, json.dumps({"text": text}), "")

        try:
            result = invoke_kernel_turn(load_mission(state_path), "Continue", root / label, command_runner=runner)
            observed[label]["reply"] = result.last_message
        except RuntimeError as error:
            observed[label]["reply"] = str(error).split(";")[0]

    with patch.dict(os.environ, {"GROK_HOME": str(home)}), patch(
        "blackhole_agent.kernels.grok_cli.shutil.which", return_value="grok",
    ):
        launch("foreign_worktree")
        own_session = seed(workspace, str(uuid4()))
        launch("mismatched_owner")
        seed(workspace, session_id)
        updates = own_session / "updates.jsonl"
        saved_updates = updates.read_text(encoding="utf-8")
        updates.write_text("", encoding="utf-8")
        launch("empty_transcript")
        updates.write_text(saved_updates, encoding="utf-8")
        launch("interrupted", occupied=True)
    fresh = {"flag": "--session-id", "same_id": True, "reply": "New conversation."}
    resumed = {"flag": "--resume", "same_id": True, "reply": saved_reply}
    fresh_cases = ("foreign_worktree", "mismatched_owner", "empty_transcript")
    passed = observed["interrupted"] == resumed and all(observed[case] == fresh for case in fresh_cases)
    return passed, observed


if __name__ == "__main__":
    with TemporaryDirectory(prefix="grok-resume-") as directory:
        passed, observed = observe(Path(directory).resolve())
    print(json.dumps({"passed": passed, "observed": observed}))
