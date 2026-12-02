"""Tests for the grounded growth scout (live-trend -> hypothesis -> sealed artifact)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blackhole_agent import grounded_growth as gg
from blackhole_agent.github_growth import TrendingRepository

FIXTURE = gg.REPO_ROOT / gg.DEFAULT_FIXTURE


def test_matched_terms_and_primary_surface() -> None:
    repo = TrendingRepository.from_search_item({"full_name": "a/mcp-tool-agent", "topics": ["mcp", "agents"],
                                                "description": "MCP tool router for agents"})
    terms = gg.repository_matched_terms(repo)
    assert "mcp" in terms and "tool" in terms and "agent" in terms
    surface, pattern = gg.repository_primary_surface(terms)
    assert surface == "src/blackhole_agent/tool_routing.py"
    assert "tool" in pattern


def test_fallback_surface_for_unmatched_repo() -> None:
    repo = TrendingRepository.from_search_item({"full_name": "a/boring-lib", "description": "a csv pretty printer"})
    surface, _ = gg.repository_primary_surface(gg.repository_matched_terms(repo))
    assert surface == gg.FALLBACK_SURFACE[0]


def test_distill_is_deterministic_and_ranked() -> None:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    repos = gg.payload_to_repositories(payload)
    first = gg.distill_hypotheses(repos)
    second = gg.distill_hypotheses(list(reversed(repos)))
    assert first == second
    scores = [item["score"] for item in first]
    assert scores == sorted(scores, reverse=True)
    assert [item["rank"] for item in first] == list(range(1, len(first) + 1))
    assert all(item["sources"] for item in first)
    assert all(item["target_surface"].startswith("src/blackhole_agent/") for item in first)


def test_replay_verify_roundtrip(tmp_path: Path) -> None:
    summary = gg.run_replay_scan(FIXTURE, output_dir=tmp_path / "scan")
    assert summary["ok"] and summary["hypothesis_count"] > 0
    verified = gg.verify_grounded_scan(tmp_path / "scan")
    assert verified["ok"], verified
    assert verified["scan_digest"] == summary["scan_digest"]


def test_tampered_payload_fails_verification(tmp_path: Path) -> None:
    gg.run_replay_scan(FIXTURE, output_dir=tmp_path / "scan")
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload["items"][0]["stargazers_count"] += 1
    (tmp_path / "scan" / "payload.json").write_text(json.dumps(payload), encoding="utf-8")
    verified = gg.verify_grounded_scan(tmp_path / "scan")
    assert not verified["ok"]
    assert not verified["checks"]["payload_digest"]


def test_builtin_proof_passes() -> None:
    result = gg.builtin_grounded_scan_proof()
    assert result["ok"], result
    assert result["tamper_detected"] is True
    assert result["repository_count"] == 8 and result["hypothesis_count"] == 3
    assert result["scan_digest"] == "e206c1ecefe448048bb7995a53a95c29ea07ad96649226537b7db60c4fa24268"


def test_cli_replay(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = gg.main(["--replay", str(FIXTURE), "--output-dir", str(tmp_path / "scan")])
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"]


def test_implementation_trace_roundtrip_and_tamper(tmp_path: Path) -> None:
    scan_dir = tmp_path / "scan"
    gg.run_replay_scan(FIXTURE, output_dir=scan_dir)
    recorded = gg.record_implementation_trace(
        scan_dir=scan_dir,
        hypothesis_rank=1,
        changed_paths=["src/blackhole_agent/tool_routing.py"],
        validation_command="uv run pytest -q",
        validation_exit_code=0,
        recorded_at="2026-07-31T20:00:00Z",
    )
    assert recorded["ok"]
    verified = gg.verify_implementation_trace(scan_dir)
    assert verified["ok"], verified
    assert verified["trace_digest"] == recorded["trace_digest"]

    trace = json.loads((scan_dir / "implementation.json").read_text(encoding="utf-8"))
    trace["validation"]["exit_code"] = 1
    (scan_dir / "implementation.json").write_text(json.dumps(trace), encoding="utf-8")
    broken = gg.verify_implementation_trace(scan_dir)
    assert not broken["ok"]


def test_builtin_grounded_growth_loop_proof_passes() -> None:
    result = gg.builtin_grounded_growth_loop_proof()
    assert result["ok"], result
    assert result["implemented_surface"] == "src/blackhole_agent/tool_routing.py"
    assert result["fixture_replay_ok"] is True
