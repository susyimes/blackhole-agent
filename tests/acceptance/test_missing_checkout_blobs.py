"""Restore real missing Git blobs and retry Unbound admission at the same commit."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import storage_budget
from blackhole_agent.unbound import create_mission, load_mission


def observe(root: Path) -> dict:
    repo, destination = root / "repo", root / "worktrees"
    repo.mkdir()

    def git(*args: str, data: bytes | None = None) -> str:
        return subprocess.check_output(["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
                                        *args], input=data, cwd=repo).decode("utf-8").strip()

    with patch.dict(os.environ, dict(TEMP=str(root), TMP=str(root), GIT_CONFIG_NOSYSTEM="1",
                                     GIT_CONFIG_GLOBAL=os.devnull, UV_OFFLINE="1")):
        git("init", "-qb", "main")
        git("commit", "-qm", "seed", "--allow-empty")
        main = git("rev-parse", "HEAD")
        files = {"a copy.bin": b"invoice\x00first", "nested/账目.bin": b"invoice\x00first", "total.bin": b"invoice\x00total"}
        oids = {name: git("hash-object", "--stdin", data=data) for name, data in files.items()}
        for name, oid in oids.items():
            git("update-index", "--add", "--cacheinfo", f"100644,{oid},{name}")
        tree = git("write-tree", "--missing-ok")
        commit = git("commit-tree", tree, "-p", main, "-m", "pending invoices")
        git("reset", "--quiet", main)
        receipt_path = repo / ".blackhole-agent/unbound/storage-budget.json"

        def admit():
            return create_mission(repo_path=repo, worktree_parent=destination, target_branch=commit,
                                  goal="Read invoices", done_when="All invoice files are readable")

        attempts = []
        with patch.multiple(storage_budget, LOADED_CONTROLLER_SHA=main, discover_attributable_roots=lambda **_: []):
            for to_restore in ("a copy.bin", "total.bin"):
                try:
                    admit()
                except storage_budget.StorageBudgetRefusal:
                    expansion = json.loads(receipt_path.read_bytes())["expansion"]
                    attempts.append(dict(expansion, checkout_absent=not destination.exists(),
                                         branch_absent=not git("branch", "--list", "unbound/*")))
                git("hash-object", "-w", "--stdin", data=files[to_restore])
            mission = load_mission(admit())
        workspace = Path(mission.workspace_path)
        observed = {
            "attempts": attempts, "expected_pairs": oids, "requested_commit": commit,
            "checked_out_commit": git("-C", str(workspace), "rev-parse", "HEAD"),
            "invoice_bytes_match": all((workspace / name).read_bytes() == data for name, data in files.items()),
            "main_unchanged": git("rev-parse", "HEAD") == main,
        }
    return observed


def verdict(root: Path) -> dict:
    observed = observe(root)
    all_paths = observed["expected_pairs"]
    expected = [all_paths, {"total.bin": all_paths["total.bin"]}]
    passed = (len(observed["attempts"]) == len(expected)
              and observed["checked_out_commit"] == observed["requested_commit"]
              and observed["invoice_bytes_match"] and observed["main_unchanged"]
              and all(item["checkout_absent"] and item["branch_absent"] and not item["allowed"]
                      and item["reason"] == "checkout_size_unknown" and item["additional_bytes"] is None
                      and item["checkout_commit"] == observed["requested_commit"]
                      and item.get("unavailable_blobs") == missing
                      and next(iter(missing)) in item["pricing_error"]
                      for item, missing in zip(observed["attempts"], expected, strict=True)))
    return {"passed": passed, "observed": observed}


def test_missing_checkout_blobs(tmp_path: Path) -> None:
    result = verdict(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="checkout-blobs-") as temporary:
        print(json.dumps(verdict(Path(temporary))))
