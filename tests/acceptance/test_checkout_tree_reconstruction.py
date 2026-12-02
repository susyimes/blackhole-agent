"""Recover a release whose root, nested directories and a file are absent from Git."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent import storage_budget
from blackhole_agent.unbound import app, create_mission, load_mission


def exercise(root):
    repo, donor, missions = (root / part for part in ("controller", "staged release", "missions"))
    repo.mkdir()

    def git(*args, cwd=repo):
        return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.PIPE).decode().strip()

    git("init", "-qb", "main")
    git("config", "user.name", "Checkout fixture")
    git("config", "user.email", "checkout@example.invalid")
    git("config", "core.autocrlf", "false")
    git("commit", "-qm", "controller", "--allow-empty")
    main = git("rev-parse", "HEAD")
    git("worktree", "add", "--quiet", "--detach", str(donor), main)
    script, invoice = "release/bin/issue", "release/账单.dat"
    files = {script: b"issue invoice\n", invoice: b"invoice\x00\xff"}
    (donor / "release/bin").mkdir(parents=True)
    for name, data in files.items():
        (donor / name).write_bytes(data)
    git("add", ".", cwd=donor)
    git("update-index", "--chmod=+x", script, cwd=donor)
    top = git("write-tree", cwd=donor)
    commit = git("commit-tree", top, "-p", main, "-m", "pinned release")
    git("update-ref", "refs/heads/release", commit)
    trees = {top, git("rev-parse", f"{commit}:release"), git("rev-parse", f"{commit}:release/bin")}
    blob = git("rev-parse", f"{commit}:{invoice}")
    indexes = [Path(git("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=p)) for p in (repo, donor)]
    matching_index = indexes[1].read_bytes()
    git("update-index", "--chmod=-x", script, cwd=donor)
    other_tree = git("write-tree", cwd=donor)
    (donor / script).write_bytes(b"pending rewrite\n")
    (donor / "private note").write_bytes(b"keep me")
    for oid in {*trees, blob, other_tree}:
        path = repo / ".git/objects" / oid[:2] / oid[2:]
        path.chmod(0o600)
        path.unlink()

    def present(oid):
        return subprocess.run(["git", "cat-file", "-e", oid], cwd=repo, capture_output=True).returncode == 0

    def snapshot():
        return (git("show-ref", "--head"), git("rev-parse", "HEAD", cwd=donor), *(path.read_bytes() for path in indexes),
                (donor / script).read_bytes(), (donor / "private note").read_bytes())

    def start():
        try:
            state = create_mission(repo_path=repo, worktree_parent=missions, target_branch=commit,
                                   goal="Open the invoice release", done_when="The pinned files are readable")
        except storage_budget.StorageBudgetRefusal as error:
            return None, error.receipt["expansion"]
        return Path(load_mission(state).workspace_path), {}

    with patch.multiple(storage_budget, LOADED_CONTROLLER_SHA=main, discover_attributable_roots=lambda **_: []):
        _, refusal = start()
        previous_command = ["blackhole-unbound", "repair-checkout-blobs", commit, "--repo-path", str(repo)]
        advised = refusal.get("repair_command")
        command = advised or previous_command

        def repair():
            run = CliRunner().invoke(app, command[1:])
            return run.exit_code, json.loads(run.stdout)

        before = snapshot()
        refused, mismatch = repair()
        workspace, second_refusal = start()
        held = (workspace is None and second_refusal.get("reason") == "checkout_size_unknown" and not missions.exists()
                and before == snapshot() and not any(present(oid) for oid in {*trees, blob, other_tree}))
        # Supply the matching staged modes while leaving the operator's working edits in place.
        indexes[1].write_bytes(matching_index)
        before = snapshot()
        repaired, first_report = repair()
        repeated, retry_report = repair()
        intact = before == snapshot() and not present(other_tree)
        workspace, _ = start()
    checkout = bool(workspace and git("rev-parse", "HEAD", cwd=workspace) == commit
                    and all((workspace / name).read_bytes() == data for name, data in files.items()))
    mode = git("ls-files", "--stage", script, cwd=workspace).split()[0] if workspace else ""
    repeat_clean = retry_report.get("recovered_trees") == [] and retry_report.get("recovered") == {}
    observed = dict(initial_refusal=refusal.get("reason"), repair_command=advised[1] if advised else None,
                    object_format=git("rev-parse", "--show-object-format"), mismatched_exit=refused,
                    mismatched_checkout_refused_and_donor_intact=held, repair_exits=[repaired, repeated],
                    directory_objects_restored=sum(map(present, trees)), donor_intact=intact,
                    pinned_checkout_matches=checkout, script_mode=mode, retry_had_no_work=repeat_clean)
    passed = (advised == ["blackhole-unbound", "repair-checkout", commit, "--repo-path", str(repo)]
              and refusal.get("unavailable_trees") == mismatch.get("unavailable_trees") == [top]
              and refused == 1 and held and repaired == repeated == 0
              and intact and checkout and mode == "100755" and all(map(present, trees)) and repeat_clean
              and set(first_report.get("recovered_trees", [])) == trees
              and set(first_report.get("recovered", {})) == {blob})
    return {"passed": passed, "observed": observed}


def verdict():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_DEFAULT_HASH"}
    with tempfile.TemporaryDirectory(prefix="checkout-index-recovery-") as temporary:
        env.update(TEMP=temporary, TMP=temporary, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", UV_OFFLINE="1")
        with patch.dict(os.environ, env, clear=True):
            return exercise(Path(temporary))


def test_checkout_tree_reconstruction():
    result = verdict()
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    print(json.dumps(verdict()))
