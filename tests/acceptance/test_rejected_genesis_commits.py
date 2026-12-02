# replay-input: capabilities/ledger.json
# replay-input: tests/fixtures/proposal_replay/benign_agent_harness.json
"""Observe Git rollback and the processes started for rejected and eligible turns."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent.unbound import KernelTurnResult, UnboundMission, run_unbound_turn, save_mission


GOAL = "Repair signed batch totals in the calculator."
DONE = "Summing seven, minus three and two returns six."


def observe(root: Path) -> dict:
    repo, work, state_path = root / "controller", root / "work", root / "mission/state.json"
    repo.mkdir()

    def git(*args, cwd=work):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, encoding="utf-8", stderr=subprocess.PIPE).strip()

    git("init", "-qb", "main", cwd=repo)
    for key, value in (("user.name", "Probe"), ("user.email", "probe@example.invalid"), ("commit.gpgSign", "false")):
        git("config", key, value, cwd=repo)
    (repo / "src").mkdir()
    source = "src/totals.py"
    (repo / source).write_bytes(b"def total(values):\n    return 0\n")
    probe = "tests/acceptance/test_total.py"
    (repo / probe).parent.mkdir(parents=True)
    trace, validator = root / "processes.txt", root / "validator.py"
    (repo / probe).write_text(
        "import json\nfrom pathlib import Path\nfrom totals import total\nvalue = total([7, -3, 2])\n"
        f"with Path({str(trace)!r}).open('a') as log:\n    print(f'probe {{value}}', file=log)\n"
        "print(json.dumps({'passed': value == 6, 'observed': {'sum': value}}))\n", encoding="utf-8",
    )
    validator.write_text(
        f"import sys\nfrom pathlib import Path\nwith Path({str(trace)!r}).open('a') as log:\n"
        "    print(f'validator {sys.argv[1]}', file=log)\nraise SystemExit(int(sys.argv[1]))\n", encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".blackhole-agent/\nlocal.note\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "Seed total calculator", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo)
    git("worktree", "add", "-qb", "mission", str(work), base, cwd=repo)
    note = work / "operator.note"
    note.write_bytes(b"keep this commit")
    git("add", note.name)
    git("commit", "-qm", "Operator handoff")
    entry = git("rev-parse", "HEAD")
    (work / "local.note").write_bytes(b"private\x00bytes")
    save_mission(state_path, UnboundMission(
        schema_version=1, mission_id="rejection", created_at="", updated_at="", repo_path=str(repo),
        workspace_path=str(work), branch="mission", target_branch="main", base_head=base, last_milestone_head=base,
    ))
    runs = {}

    def tick(name, *, goal=GOAL, done=DONE, exit_code=0, prepare=None):
        def reply(state, prompt, turn_dir, **kwargs):
            if prepare:
                prepare()
            (work / source).write_bytes(b"def total(values):\n    return sum(values)\n")
            decision = dict(
                status="complete", mission_goal=goal, done_when=done, done_when_met=True,
                capability_delta="Sum signed inputs.", outcome_evidence=["The calculator returns 6."],
                acceptance_probe=probe, validation=[{"command": f'"{sys.executable}" "{validator}" {exit_code}',
                                                    "exit_code": 0}],
            )
            return KernelTurnResult(state.kernel, json.dumps(decision), "", (), "")

        record = run_unbound_turn(state_path, kernel_runner=reply)
        events = trace.read_text().splitlines() if trace.exists() else []
        trace.unlink(missing_ok=True)
        runs[name] = {"status": record["effective_status"], "processes": events, "commit": bool(record["commit_sha"]),
                      "contract": record["done_when"], "reasons": record["milestone_gate"]["reasons"]}
        return record

    def rejected_drafts():
        nonlocal rejected_tip
        draft = work / "draft.txt"
        draft.write_text("first draft", encoding="utf-8")
        git("add", draft.name)
        git("commit", "-qm", "First draft")
        draft.write_text("second draft", encoding="utf-8")
        (work / ".gitignore").write_text(".blackhole-agent/\n", encoding="utf-8")
        git("add", "local.note")
        git("rm", "-q", note.name)
        git("commit", "-qam", "Second draft")
        rejected_tip = git("rev-parse", "HEAD")
        (work / "loose.txt").write_bytes(b"uncommitted")

    rejected_tip = ""
    first = tick("genesis_rejected", goal="none", prepare=rejected_drafts)
    ref = (first.get("rejected_workspace_restore") or {}).get("recovery_ref")
    restored = git("rev-parse", "HEAD") == entry and git("write-tree") == git("rev-parse", f"{entry}^{{tree}}")
    drafts = [git("show", f"{rev}:draft.txt") for rev in (ref + "^", ref)] if ref else []
    clean = not git("status", "--porcelain", "--untracked-files=all")
    tick("validator_failed", exit_code=7)
    tick("contract_rejected", done="Return a placeholder instead of adding the inputs.")
    tick("eligible")
    observed = {
        "selection_rejected": first["selection_gate"]["accepted"] is False,
        "entry_restored": restored and clean, "recovered_drafts": drafts,
        "tip_recoverable": bool(ref) and git("rev-parse", ref) == rejected_tip,
        "next_parent_is_entry": git("rev-parse", "HEAD^") == entry,
        "changed_since_entry": git("diff", "--name-only", entry, "HEAD").splitlines(),
        "operator_note_kept": note.is_file() and note.read_bytes() == b"keep this commit",
        "ignored_bytes_kept": (work / "local.note").is_file() and (work / "local.note").read_bytes() == b"private\x00bytes",
        "main_untouched": git("rev-parse", "main") == base, "runs": runs,
    }
    expected_runs = {
        "genesis_rejected": ("continue", [], False, ""),
        "validator_failed": ("continue", ["probe 0", "probe 6", "validator 7"], False, DONE),
        "contract_rejected": ("continue", [], False, DONE),
        "eligible": ("complete", ["probe 0", "probe 6", "validator 0"], True, DONE),
    }
    passed = (all(observed[key] for key in ("selection_rejected", "entry_restored", "tip_recoverable",
                  "next_parent_is_entry", "operator_note_kept", "ignored_bytes_kept", "main_untouched"))
              and drafts == ["first draft", "second draft"] and observed["changed_since_entry"] == [source]
              and all(tuple(run[key] for key in ("status", "processes", "commit", "contract")) == expected_runs[name]
                      for name, run in runs.items())
              and any("exit 7" in reason for reason in runs["validator_failed"]["reasons"])
              and any("bound done_when" in reason for reason in runs["contract_rejected"]["reasons"]))
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-rejected-commits-") as directory:
        try:
            outcome = observe(Path(directory))
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            outcome = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(outcome))
