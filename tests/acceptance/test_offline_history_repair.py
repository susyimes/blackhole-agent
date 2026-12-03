"""Recover a damaged release from an independent backup, then read its history without the backup."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent.unbound import app


def observe(root):
    backup, repo, shared, checkout = (root / name for name in (f"backup{os.pathsep}副本", "operator", "shared", "release"))
    backup.mkdir()

    def git(cwd, *args, check=True):
        return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True)

    def oid(cwd, revision):
        return git(cwd, "rev-parse", revision).stdout.strip().decode("ascii")

    git(backup, "init", "-qb", "main")
    git(backup, "config", "user.name", "Repair fixture")
    git(backup, "config", "user.email", "repair@example.invalid")
    name = "reports/十月.bin"
    path = backup / name
    path.parent.mkdir()
    versions = (b"opening\x00\xff", b"corrected\x00\xfe", b"closed\x00\xfd")
    history = []
    for version in versions:
        path.write_bytes(version)
        git(backup, "add", "--", name)
        git(backup, "commit", "-qm", version[:4].decode("ascii"))
        history.append(oid(backup, "HEAD"))
    def commit_tree(tree, *parents):
        return git(backup, "commit-tree", tree, *parents, "-m", "release audit").stdout.decode().strip()

    audit = commit_tree(history[0] + "^{tree}", "-p", history[0])
    pin = commit_tree("HEAD^{tree}", "-p", history[-1], "-p", audit)
    git(backup, "update-ref", "HEAD", pin, history[-1])
    git(root, "clone", "--quiet", "--no-hardlinks", str(backup), str(repo))
    git(root, "clone", "--quiet", "--shared", str(backup), str(shared))
    (repo / name).write_bytes(b"staged correction")
    git(repo, "add", "--", name)
    (repo / name).write_bytes(b"work in progress")
    (repo / "private.txt").write_bytes(b"operator notes")
    index = repo / ".git/index"
    before = (index.read_bytes(), git(repo, "show-ref", "--head").stdout)

    path.write_bytes(b"private later release")
    git(backup, "commit", "-qam", "future")
    future = (oid(backup, "HEAD"), oid(backup, "HEAD:" + name))
    historical_blob = oid(backup, history[0] + ":" + name)
    lost = {pin, audit, history[1], oid(backup, pin + ":reports"), oid(backup, pin + ":" + name), historical_blob}

    def loose(cwd, obj):
        return cwd / ".git/objects" / obj[:2] / obj[2:]

    def objects():
        listing = git(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        return set(listing.stdout.decode("ascii").splitlines())

    def repair(destination):
        run = CliRunner().invoke(app, ["repair-history", pin, "--repo-path", str(destination), "--from-repo", str(backup)])
        try:
            return run.exit_code, json.loads(run.stdout).get("restored_objects")
        except ValueError:  # A CLI without this operation can still be assessed by reading its actual Git data.
            return run.exit_code, None

    for obj in lost:
        file = loose(repo, obj)
        file.chmod(0o600)
        file.unlink()
    held = loose(backup, historical_blob)
    held.rename(root / "held-object")
    damaged = objects()
    refused, _ = repair(repo)
    after_refusal = objects()
    held.write_bytes(loose(backup, oid(backup, pin + ":" + name)).read_bytes())
    corrupt, _ = repair(repo)
    after_corruption = objects()
    held.unlink()
    (root / "held-object").rename(held)
    first, retry = repair(repo), repair(repo)
    shared_first, shared_retry = repair(shared), repair(shared)
    backup.rename(root / "disconnected")
    refs = git(repo, "show-ref", "--head", check=False)
    intact = (index.read_bytes(), refs.stdout) == before and (repo / name).read_bytes() == b"work in progress"
    intact = intact and (repo / "private.txt").read_bytes() == b"operator notes"
    materialized = git(repo, "worktree", "add", "--quiet", "--detach", str(checkout), pin, check=False).returncode == 0
    log = git(repo, "rev-list", pin, check=False)

    def reads(cwd, revision, expected):
        result = git(cwd, "show", revision + ":" + name, check=False)
        return result.returncode == 0 and result.stdout == expected

    readable = [reads(repo, commit, data) for commit, data in zip(history, versions)]
    shared_read = reads(shared, pin + "^2", versions[0])
    installed = objects()
    checks = {
        "incomplete_backup_refused": refused == 1 and after_refusal == damaged,
        "corrupt_backup_refused": corrupt == 1 and after_corruption == damaged,
        "only_missing_objects_installed": installed - damaged == lost and first == (0, len(lost)),
        "shared_history_readable": shared_first[0] == 0 and shared_read,
        "retries_empty": retry == shared_retry == (0, 0),
        "checkout_matches": materialized and (checkout / name).read_bytes() == versions[-1],
        "history_matches": log.returncode == 0 and set(log.stdout.decode().splitlines()) == {*history, audit, pin},
        "all_versions_readable": all(readable),
        "operator_state_intact": intact,
        "unrelated_objects_absent": installed.isdisjoint(future),
    }
    return {"passed": all(checks.values()), "observed": {
        **checks, "installs": [first, retry], "shared_installs": [shared_first, shared_retry],
    }}


def verdict():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_") or key == "GIT_DEFAULT_HASH"}
    with tempfile.TemporaryDirectory(prefix="history-repair-") as folder:
        with patch.dict(os.environ, dict(env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                                         GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="1"), clear=True):
            return observe(Path(folder))


def test_offline_history_repair():
    for algorithm in ("sha1", "sha256"):
        with patch.dict(os.environ, GIT_DEFAULT_HASH=algorithm):
            result = verdict()
            assert result["passed"], result["observed"]


if __name__ == "__main__":
    print(json.dumps(verdict()))
