"""Verify the invocable hygiene proof and its registration cases."""

from blackhole_agent.loop_acceptance_hygiene import builtin_acceptance_hygiene_proof


def test_builtin_proof_is_green() -> None:
    hygiene_proof = builtin_acceptance_hygiene_proof()
    assert hygiene_proof["ok"], hygiene_proof.get("failed")
    assert hygiene_proof["used_skill_route_discovery"] is False
