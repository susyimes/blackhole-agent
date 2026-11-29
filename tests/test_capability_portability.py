"""Tests for the goal-stack portability proof."""

from __future__ import annotations

import json
import io
import os
import tarfile
from pathlib import Path

import pytest

from blackhole_agent.capability_portability import (
    _extract_archive,
    _stamp_capability_red,
    _watchdog_summary,
    builtin_portability_plane,
    checkout_pristine_source,
    run_portability_plane,
    verify_portability_report,
    write_portability_report,
)


@pytest.mark.parametrize("name", ["../outside", "/outside", "C:/outside", "C:outside", "a\\..\\outside", "a:stream"])
def test_checkout_rejects_escaping_archive_members(tmp_path: Path, name: str) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo(name)
        info.size = 4
        archive.addfile(info, io.BytesIO(b"data"))
    buffer.seek(0)
    with pytest.raises(ValueError, match="unsupported archive path"):
        _extract_archive(buffer, tmp_path / "checkout")
    assert not (tmp_path / "outside").exists()


def test_checkout_refuses_existing_content_and_archive_links(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "../outside"
        archive.addfile(info)
    buffer.seek(0)
    with pytest.raises(ValueError, match="unsupported archive path or link"):
        _extract_archive(buffer, tmp_path / "checkout")
    marker = tmp_path / "checkout" / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError, match="must be empty"):
        _extract_archive(buffer, marker.parent)
    assert marker.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable bit")
def test_checkout_preserves_executable_files(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("run.sh")
        info.mode = 0o755
        info.size = 7
        archive.addfile(info, io.BytesIO(b"exit 0\n"))
    buffer.seek(0)
    _extract_archive(buffer, tmp_path / "checkout")
    assert (tmp_path / "checkout" / "run.sh").stat().st_mode & 0o777 == 0o755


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
