# replay-input: capabilities/ledger.json
# replay-input: tests/fixtures/proposal_replay/benign_agent_harness.json
"""Replay the missing completion flag from mission 20261128T173241Z-c3faa537."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent import unbound


GOAL = "Repair quoted carrier names in shipment imports."
CONDITION = "Importing a quoted carrier name yields two fields."
PROBE = "tests/acceptance/test_shipment.py"
SESSION = "shipment-session"
FLAGS = {"explicit_false": False, "string_false": "false", "explicit_true": True}


def observe(root, case):
    root.mkdir()
    work = root / "checkout"
    source = work / "src" / "shipment.py"
    source.parent.mkdir(parents=True)
    source.write_text("def fields(row): return row.split(',')\n", encoding="utf-8")
    (work / ".gitignore").write_text(".blackhole-agent/\n__pycache__/\n", encoding="utf-8")
    probe = work / PROBE
    probe.parent.mkdir(parents=True)
    probe.write_text(
        "import json\nfrom shipment import fields\n"
        "row = fields('\"Ada, Inc.\",42')\n"
        "print(json.dumps({'passed': row == ['Ada, Inc.', '42'], 'observed': row}))\n", encoding="utf-8",
    )

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=work, stderr=subprocess.PIPE, text=True).strip()

    git("init", "-qb", "main")
    git("config", "user.name", "Shipment fixture")
    git("config", "user.email", "shipments@example.invalid")
    git("config", "commit.gpgSign", "false")
    git("add", ".")
    git("commit", "-qm", "seed")
    head = git("rev-parse", "HEAD")
    path = root / "mission" / "state.json"
    genesis = case == "omitted"
    unbound.save_mission(path, unbound.UnboundMission(
        schema_version=1, mission_id=case, created_at="", updated_at="", repo_path=str(work),
        workspace_path=str(work), branch="main", target_branch="main", stage="genesis" if genesis else "execution",
        selection_checked=not genesis, goal="" if genesis else GOAL, done_when="" if genesis else CONDITION,
        kernel="codex", base_head=head, last_milestone_head=head,
    ))
    check = "git ls-files --error-unmatch absent.file" if case == "failed_command" else "git diff --check"
    decision = {
        "status": "complete", "summary": "Repaired shipment imports.", "capability_delta": "Read quoted fields.",
        "outcome_evidence": ["The imported row has two fields."], "acceptance_probe": PROBE,
        "validation": [{"command": check, "exit_code": 0}],
    }
    if genesis:
        decision.update(mission_goal=GOAL, done_when=CONDITION)
    if case in FLAGS:
        decision["done_when_met"] = FLAGS[case]
    calls = []

    def transport(argv, *, input, **kwargs):
        session = "" if case == "no_session" else SESSION
        if "Milestone semantics" in input or GOAL in input:
            calls.append("work")
            candidate = "import csv\ndef fields(row): return next(csv.reader([row]))\n"
            if case == "unmet_probe":
                candidate = "def fields(row): return row.split(',', 1)\n"
            source.write_text(candidate, encoding="utf-8")
            message = json.dumps(decision)
        else:
            resumed = "resume" in argv and argv[argv.index("resume") + 1] == SESSION
            calls.append("confirm" if resumed and CONDITION in input and "done_when_met" in input else "other")
            if case == "lost_reply":
                return subprocess.CompletedProcess(argv, 1, "", "session disconnected")
            replies = {"declined": "false", "replacement": json.dumps({**decision, "done_when_met": True})}
            message = replies.get(case, "true")
            if case == "wrong_session":
                session = "other-session"
        Path(argv[argv.index("--output-last-message") + 1]).write_text(message, encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"type": "thread.started", "thread_id": session}), "")

    def run(state, prompt, attempt, **kwargs):
        return unbound.invoke_kernel_turn(state, prompt, attempt, command_runner=transport)

    record = unbound.run_unbound_turn(path, kernel_runner=run)
    replays = record["milestone_gate"]["validation_replay"]
    behavior = next(row for row in replays if row["command"] == "controller:behavior-acceptance")
    command = next(row for row in replays if row["command"] == check)
    return {
        "calls": calls, "status": record["effective_status"], "commits": int(git("rev-list", "--count", head + "..HEAD")),
        "fields": behavior["candidate"]["outcome"]["observed"], "probe_passed": behavior["ok"],
        "command_exit": command["reproduced_exit_code"], "original_condition": record["done_when"] == CONDITION,
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-completion-") as directory:
        root = Path(directory)
        os.environ["BLACKHOLE_DURABLE_ROOT"] = str(root / "durable")
        os.environ["UV_OFFLINE"] = "1"
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
            os.environ.pop(name, None)
        observed = {}
        passed = True
        for case in ("omitted", *FLAGS, "declined", "replacement", "wrong_session", "lost_reply",
                     "no_session", "failed_command", "unmet_probe"):
            try:
                row = observed[case] = observe(root / case, case)
                commits = int(case in {"omitted", "explicit_true"})
                calls = ["work"] if case in FLAGS or case == "no_session" else ["work", "confirm"]
                passed &= (row["calls"] == calls and row["commits"] == commits and row["original_condition"]
                           and row["status"] == ("complete" if commits else "continue")
                           and row["probe_passed"] == (case != "unmet_probe")
                           and (row["fields"] == ["Ada, Inc.", "42"]) == (case != "unmet_probe")
                           and (row["command_exit"] == 0) == (case != "failed_command"))
            except Exception as error:
                observed[case] = {"error": f"{type(error).__name__}: {error}"}
                passed = False
        print(json.dumps({"passed": passed, "observed": observed}))
