# replay-input: capabilities/ledger.json
# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
# replay-input: tests/fixtures/proposal_replay/benign_agent_harness.json
"""A successful validation replay must not move the mission to untested Git contents."""

import json
import runpy
import tempfile
from pathlib import Path

from blackhole_agent import unbound


def observe(root, edit):
    helper = Path(unbound.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = runpy.run_path(str(helper))["PromotionFixture"](root, checkout="checkout")
    repo, git = fixture.repo, fixture.git
    git("symbolic-ref", "HEAD", "refs/heads/mission")
    for key, value in (("user.name", "Probe"), ("user.email", "probe@example.invalid"), ("commit.gpgSign", "false")):
        git("config", key, value)
    source = fixture.write("src/result.py", "VALUE = 0\n")
    head = fixture.commit("Original result")

    fixture.write("tests/acceptance/check_result.py", "import json\nfrom result import VALUE\n"
                  "print(json.dumps(dict(passed=VALUE == 1, observed=dict(value=VALUE))))\n")
    source.write_text("VALUE = 1\n", encoding="utf-8")
    git("add", "src/result.py")
    action = {
        "source": "p.write_bytes(b'VALUE = 2\\n')",
        "index": "Path('extra.txt').write_text('late'); subprocess.check_call(['git','add','extra.txt'])",
    }[edit]
    state_path = root / "mission/state.json"
    unbound.save_mission(state_path, unbound.UnboundMission(
        schema_version=1, mission_id="replay-drift", created_at="", updated_at="", repo_path=str(repo),
        workspace_path=str(repo), branch="mission", target_branch="mission", base_head=head,
        last_milestone_head=head, goal="Deliver the updated result", done_when="The result equals one.",
        stage="execution", selection_checked=True,
    ))

    def tick(state, prompt, turn_dir, **kwargs):
        command = "from pathlib import Path; import subprocess; p = Path('src/result.py'); assert 'VALUE = 1' in p.read_text()"
        if state.iteration == 0:
            command += "; " + action
        return unbound.KernelTurnResult(state.kernel, json.dumps({
            "status": "complete", "done_when_met": True, "capability_delta": "The result advanced to one.",
            "outcome_evidence": ["The result check observed one."],
            "acceptance_probe": "tests/acceptance/check_result.py",
            "validation": [{"command": f'python -c "{command}"', "exit_code": 0}],
        }), "", (), "")

    first = unbound.run_unbound_turn(state_path, kernel_runner=tick)
    observed = {
        "status": first["effective_status"],
        "head_unchanged": git("rev-parse", "HEAD") == head,
        "committed": git("show", "HEAD:src/result.py"),
        "staged": git("diff", "--cached", "--name-only").splitlines(),
        "extra_committed": "extra.txt" in git("ls-tree", "--name-only", "HEAD").splitlines(),
        "operator_bytes": source.read_text(encoding="utf-8").strip(),
        "milestones": unbound.load_mission(state_path).milestone_count,
        "checks": [row["ok"] for row in first["milestone_gate"]["validation_replay"]],
        "reasons": first["milestone_gate"]["reasons"],
    }
    expected = (["src/result.py"], "VALUE = 2") if edit == "source" else (["extra.txt", "src/result.py"], "VALUE = 1")
    refused = (observed["status"] == "continue" and observed["head_unchanged"] and observed["milestones"] == 0
               and observed["checks"] == [True, True] and (observed["staged"], observed["operator_bytes"]) == expected
               and git("show", ":src/result.py") == "VALUE = 1"
               and (edit != "index" or git("show", ":extra.txt") == "late"))
    if refused:
        if edit == "index":
            git("reset", "-q", "HEAD", "--", "extra.txt")
            (repo / "extra.txt").unlink()
        source.write_text("VALUE = 1\n", encoding="utf-8")
        retry = unbound.run_unbound_turn(state_path, kernel_runner=tick)
        observed["retry"] = {
            "status": retry["effective_status"], "committed": git("show", "HEAD:src/result.py"),
            "commits": git("rev-list", "--count", f"{head}..HEAD"),
            "milestones": unbound.load_mission(state_path).milestone_count,
        }
    return refused and observed.get("retry") == {
        "status": "complete", "committed": "VALUE = 1", "commits": "1", "milestones": 1,
    }, observed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-replay-drift-") as directory:
        results = {edit: observe(Path(directory) / edit, edit) for edit in ("source", "index")}
    print(json.dumps({"passed": all(passed for passed, _ in results.values()),
                      "observed": {edit: result for edit, (_, result) in results.items()}}))
