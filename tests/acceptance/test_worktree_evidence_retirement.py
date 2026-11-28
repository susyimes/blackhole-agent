"""Recover mission evidence and disk space after a collector exits before Git removal."""

import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blackhole_agent.unbound import UnboundMission, mission_root, reclaim_mission_worktrees, save_mission


EVIDENCE = {
    ".blackhole-agent/mission notes/回放.bin": bytes(range(256)) + b"\r\n\0",
    ".blackhole-agent/rollback/point.txt": b"original\r\n",
}


def collect(repo, *, preview=False, interrupt=False):
    def run(command, **kwargs):
        if interrupt and command[:3] == ["git", "worktree", "remove"]:
            os._exit(73)  # The storage process died with a real checkout still registered.
        return subprocess.run(command, **kwargs)

    return reclaim_mission_worktrees(repo, ancestor_refs=("origin/main",), keep_recent=1,
                                     dry_run=preview, command_runner=run)


def observe(root):
    repo = root / "repo"
    repo.mkdir()

    def git(*args, cwd=repo):
        return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.PIPE).decode().strip()

    git("init", "-b", "main")
    git("config", "user.name", "Evidence fixture")
    git("config", "user.email", "gc@example.invalid")
    (repo / ".gitignore").write_bytes(b".blackhole-agent/\n.env\n")
    (repo / "payload.bin").write_bytes(bytes(range(256)) * 4096)
    tracked = Path(".blackhole-agent/published.txt")
    (repo / tracked).parent.mkdir()
    (repo / tracked).write_bytes(b"tracked record\n")
    git("add", ".")
    git("add", "-f", tracked.as_posix())
    git("commit", "-m", "published payload")
    head = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", head)
    records = mission_root(repo) / "missions"
    trees = root / ".repo-unbound-worktrees"
    names = ("released", "interrupted", "recent", "active", "unpublished", "draft", "secret", "hidden-draft")
    for n, name in enumerate(names):
        tree = trees / name
        branch = "mission/" + name
        git("worktree", "add", "-b", branch, str(tree), head)
        for path, data in EVIDENCE.items():
            file = tree / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        if name == "unpublished":
            git("commit", "--allow-empty", "-m", "local work", cwd=tree)
        if name == "draft":
            (tree / tracked).write_bytes(b"staged draft")
            git("add", "-u", cwd=tree)
            (tree / tracked).write_bytes(b"working draft")
        if name == "secret":
            (tree / ".env").write_bytes(b"private local data")
        if name == "hidden-draft":
            git("update-index", "--assume-unchanged", tracked.as_posix(), cwd=tree)
            (tree / tracked).write_bytes(b"local edit hidden from Git status")
        state = UnboundMission(
            schema_version=1, mission_id=name, repo_path=str(repo), workspace_path=str(tree), branch=branch,
            target_branch="main", created_at=f"2026-01-{n+1:02d}", updated_at="", base_head=head,
            last_milestone_head=git("rev-parse", "HEAD", cwd=tree), status="active" if name == "active" else "complete",
        )
        save_mission(records / name / "state.json", state)

    def logical_bytes():
        storage = [records, *root.glob(".repo-*-worktrees")]
        return sum(p.stat().st_size for base in storage for p in base.rglob("*") if p.is_file())

    def registrations():
        return set(git("worktree", "list", "--porcelain").split("\n\n"))

    original = registrations()
    before = logical_bytes()
    planned = collect(repo, preview=True)
    preview_intact = all((trees / name / path).read_bytes() == data for name in names for path, data in EVIDENCE.items())
    preview_intact &= registrations() == original and not any(records.glob("*/worktree-evidence"))
    worker = subprocess.run([sys.executable, __file__, "--interrupt", str(repo)], timeout=45)
    late = trees / "interrupted/.blackhole-agent/mission notes/late.bin"
    late.parent.mkdir(parents=True, exist_ok=True)
    late.write_bytes(b"written at the old address after interruption")

    def resume():
        command = [sys.executable, "-m", "blackhole_agent.unbound", "worktrees-gc", "--repo-path", str(repo),
                   "--keep-recent", "1"]
        return json.loads(subprocess.check_output(command, timeout=60))

    with ThreadPoolExecutor(max_workers=2) as pool:
        retries = [pool.submit(resume) for _ in range(2)]
        reports = [retry.result() for retry in retries]
    receipts = [item for report in reports for item in report["reclaimed"] if item["removed"]]

    def recovered(name):
        locations = [Path(item["evidence_path"]) for item in receipts if item.get("evidence_path")
                     and item["mission_id"] == name]
        if len(locations) != 1 or not locations[0].is_relative_to(records / name):
            return False
        archive = locations[0]
        contents = [(Path(*p.relative_to(archive).parts[1:]).as_posix(), p.read_bytes())
                    for p in archive.rglob("*") if p.is_file()]
        return sorted(contents) == sorted(EVIDENCE.items())

    kept = [name for name in names[2:] if all(
        (trees / name / p).is_file() and (trees / name / p).read_bytes() == data for p, data in EVIDENCE.items()
    ) and not (records / name / "worktree-evidence").exists()]
    retired = tuple("branch refs/heads/mission/" + name for name in names[:2])
    remaining = registrations()
    observed = {
        "preview": sorted(row["mission_id"] for row in planned["reclaimed"]), "preview_intact": preview_intact,
        "worker_exit": worker.returncode, "recovered": [name for name in names[:2] if recovered(name)],
        "released": not (trees / "released").exists(), "kept": kept, "gc_ok": all(r["ok"] for r in reports),
        "both_registrations_gone": not any(block.endswith(retired) for block in remaining),
        "control_registrations_intact": remaining == {block for block in original if not block.endswith(retired)},
        "logical_bytes_released": before - logical_bytes(),
        "late_write_survived": late.is_file() and late.read_bytes() == b"written at the old address after interruption",
        "drafts_intact": git("show", ":" + tracked.as_posix(), cwd=trees / "draft") == "staged draft"
        and (trees / "draft" / tracked).read_bytes() == b"working draft",
        "secret_intact": (trees / "secret" / ".env").read_bytes() == b"private local data",
        "hidden_draft_intact": (trees / "hidden-draft" / tracked).read_bytes() == b"local edit hidden from Git status",
    }
    passed = (
        observed["preview"] == sorted(names[:2]) and observed["worker_exit"] == 73
        and observed["kept"] == list(names[2:]) and observed["recovered"] == list(names[:2])
        and observed["logical_bytes_released"] >= 2 * (repo / "payload.bin").stat().st_size
        and all(observed[key] for key in ("preview_intact", "released", "gc_ok", "both_registrations_gone",
                                          "control_registrations_intact", "late_write_survived", "drafts_intact",
                                          "secret_intact", "hidden_draft_intact"))
    )
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--interrupt"]:
        collect(Path(sys.argv[2]), interrupt=True)
    else:
        with tempfile.TemporaryDirectory(prefix="bh-evidence-") as directory:
            print(json.dumps(observe(Path(directory))))
