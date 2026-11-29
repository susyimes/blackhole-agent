"""Unit tests for scheduled acceptance-sweep hygiene."""

from __future__ import annotations

import json
from pathlib import Path

from blackhole_agent.loop_acceptance_hygiene import (
    dispatch_acceptance_hygiene,
    hygiene_registration_path,
    load_hygiene_registration,
    schedule_acceptance_hygiene,
)

def test_dispatch_skips_missing_or_disabled_registration(tmp_path: Path) -> None:
    repo = tmp_path
    skipped = dispatch_acceptance_hygiene(repo)
    assert skipped["ran"] is False
    assert skipped["skip_reason"] == "not_registered"

    schedule_acceptance_hygiene(repo)
    registration = load_hygiene_registration(repo)
    assert registration is not None
    registration["enabled"] = False
    hygiene_registration_path(repo).parent.mkdir(parents=True, exist_ok=True)
    hygiene_registration_path(repo).write_text(json.dumps(registration), encoding="utf-8")
    disabled = dispatch_acceptance_hygiene(repo)
    assert disabled["ran"] is False
    assert disabled["skip_reason"] == "not_enabled"


def test_builtin_proof_is_green() -> None:
    from blackhole_agent.loop_acceptance_hygiene import builtin_acceptance_hygiene_proof

    result = builtin_acceptance_hygiene_proof()
    assert result["ok"], result.get("failed")
    assert result["used_skill_route_discovery"] is False
