"""Verify the invocable hygiene proof and its registration cases."""

import pytest

from blackhole_agent.loop_acceptance_hygiene import builtin_acceptance_hygiene_proof


@pytest.fixture(scope="module")
def hygiene_proof() -> dict:
    return builtin_acceptance_hygiene_proof()


def test_dispatch_skips_missing_or_disabled_registration(hygiene_proof: dict) -> None:
    assert hygiene_proof["checks"]["unregistered_dispatch_skips"]
    assert hygiene_proof["checks"]["disabled_registration_skips"]


def test_builtin_proof_is_green(hygiene_proof: dict) -> None:
    assert hygiene_proof["ok"], hygiene_proof.get("failed")
    assert hygiene_proof["used_skill_route_discovery"] is False
