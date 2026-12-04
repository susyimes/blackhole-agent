"""Tests for the goal-stack portability proof."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from blackhole_agent.capability_portability import (
    _stamp_capability_red,
    _tree_entries,
    _watchdog_summary,
    builtin_portability_plane,
    checkout_pristine_source,
    run_portability_plane,
    verify_portability_report,
    write_portability_report,
)


@pytest.mark.parametrize("name", ["../outside", "/outside", "C:/outside", "C:outside", "a\\..\\outside", "a:stream",
                                  "src/.Git/config"])
def test_checkout_rejects_escaping_paths(name: str) -> None:
    with pytest.raises(ValueError, match="unsupported snapshot path"):
        list(_tree_entries(io.BytesIO(b"100644 blob id\t" + name.encode() + b"\0")))


def test_committed_modes_and_incomplete_export(tmp_path: Path) -> None:
    def git(*args, data=None):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                        "-c", "commit.gpgsign=false", *args], cwd=tmp_path, input=data).decode().strip()

    def commit():
        return git("commit-tree", git("write-tree", "--missing-ok"), "-m", "snapshot")

    git("init", "-q")
    blob = git("hash-object", "-w", "--stdin", data=b"exit 0\n")
    for name in ("pyproject.toml", "schemas/input", "tests/case", "capabilities/rule", "src/run"):
        mode = "100755" if name == "src/run" else "100644"
        git("update-index", "--add", "--cacheinfo", mode, blob, name)
    git("update-index", "--add", "--cacheinfo", "160000", commit(), "src/submodule")
    dest = tmp_path / "export"
    checkout_pristine_source(dest, repo=tmp_path, revision=commit())
    assert list((dest / "src/submodule").iterdir()) == []
    assert (dest / "src/run").read_bytes() == b"exit 0\n"
    assert _watchdog_summary(dest)["exit_code"] != 0
    if os.name != "nt":
        assert (dest / "src/run").stat().st_mode & 0o777 == 0o755
    with pytest.raises(FileExistsError, match="must be empty"):
        checkout_pristine_source(dest, repo=tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match=r"No unique .gitmodules entry for submodule src/submodule at"):
        checkout_pristine_source(empty, repo=tmp_path, revision=commit(), recurse_submodules=True)
    assert not any(empty.iterdir())
    for mode, oid, reason in (("120000", blob, "unsupported snapshot mode"),
                              ("100644", git("hash-object", "--stdin", data=b"unavailable\n"), "blob unavailable")):
        git("update-index", "--add", "--cacheinfo", mode, oid, "tests/unavailable")
        with pytest.raises(ValueError, match=reason):
            checkout_pristine_source(empty, repo=tmp_path, revision=commit())
        assert list(empty.iterdir()) == []


def test_pristine_checkout_contains_tracked_source(tmp_path: Path) -> None:
    result = checkout_pristine_source(tmp_path / "checkout")
    assert (tmp_path / "checkout" / "src" / "blackhole_agent" / "capability_application.py").exists()
    assert (tmp_path / "checkout" / "capabilities" / "ledger.json").exists()
    assert (tmp_path / "checkout" / "tests" / "fixtures").is_dir()
    assert result["file_count"] > 100


def test_watchdog_runs_green_in_pristine_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout_pristine_source(checkout)
    summary = _watchdog_summary(checkout)
    assert summary["ok"] is True
    assert summary["healthy_count"] == summary["goal_count"]
    assert summary["drifted_goals"] == []


def test_corrupted_checkout_flags_drift(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout_pristine_source(checkout)
    _stamp_capability_red(checkout, "domain.tool-routing")
    summary = _watchdog_summary(checkout)
    assert summary["ok"] is False
    assert summary["exit_code"] != 0
    assert summary["drifted_goals"] == ["routed-triage-record"]


def test_run_portability_plane_end_to_end() -> None:
    report = run_portability_plane()
    assert report["ok"] is True, report["portability"]
    assert report["portability"]["pristine_ok"] is True
    assert report["portability"]["cross_checkout_determinism"] is True
    assert report["portability"]["corruption_detected"] is True
    assert report["portability"]["application_score"] == 1.0
    assert report["portability"]["synthesis_score"] == 1.0
    synthesis_a = report["checkouts"]["pristine_a"]["synthesis"]
    synthesis_b = report["checkouts"]["pristine_b"]["synthesis"]
    assert synthesis_a["ok"] is True
    assert synthesis_a["report_digest"] == synthesis_b["report_digest"]


def test_sealed_report_verifies_and_tamper_fails(tmp_path: Path) -> None:
    report = run_portability_plane()
    out = tmp_path / "report"
    summary = write_portability_report(report, out)
    assert summary["ok"] is True
    verified = verify_portability_report(out)
    assert verified["ok"] is True, verified

    tampered = json.loads((out / "report.json").read_text(encoding="utf-8"))
    tampered["checkouts"]["corrupted"]["watchdog"]["drifted_goals"] = []
    (out / "report.json").write_text(json.dumps(tampered), encoding="utf-8")
    assert verify_portability_report(out)["ok"] is False


def test_builtin_portability_plane_proof() -> None:
    result = builtin_portability_plane()
    assert result["ok"] is True, result
    assert result["portability"]["pristine_ok"] is True
    assert result["portability"]["corruption_detected"] is True
    assert result["portability"]["synthesis_score"] == 1.0
    assert result["tamper_detected"] is True
    assert result["misgrade_detected"] is True
    assert result["used_skill_route_discovery"] is False


def test_bootstrap_seed_matches_live_portability_contract() -> None:
    # The seed registry re-installs bootstrap capabilities on every reseed;
    # its portability definition must assert the synthesis cycle or a reseed
    # silently reverts the ledger to the pre-synthesis contract.
    from blackhole_agent.capability_compounder import (
        default_ledger_path,
        load_ledger,
        seed_bootstrap_capabilities,
    )
    from blackhole_agent.capability_portability import REPO_ROOT

    ledger = load_ledger(default_ledger_path(REPO_ROOT))
    seeded = seed_bootstrap_capabilities(ledger)
    seed = seeded.capabilities["capability.portability-proof"]
    assert "synthesis_score')==1.0" in seed.proof_command
    assert "capability.synthesis-plane" in seed.dependencies
    assert "capabilities/synthesized-steps.json" in seed.behavior_paths
