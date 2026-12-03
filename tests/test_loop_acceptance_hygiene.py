"""Verify the invocable hygiene proof and its registration cases."""

from blackhole_agent import regression_history
from blackhole_agent.loop_acceptance_hygiene import builtin_acceptance_hygiene_proof
from tests.acceptance.test_promotion_locked_dependencies import PromotionFixture


def test_builtin_proof_is_green() -> None:
    hygiene_proof = builtin_acceptance_hygiene_proof()
    assert hygiene_proof["ok"], hygiene_proof.get("failed")
    assert hygiene_proof["used_skill_route_discovery"] is False


def test_merge_parent_replay_resumes_and_respects_shallow_history(tmp_path, monkeypatch):
    shop = PromotionFixture(tmp_path)
    probe = "tests/acceptance/test_price.py"
    shop.write(probe, 'import json\nfrom catalog import price\n'
                      'print(json.dumps({"passed": price == 100, "observed": price}))\n')
    shop.write("src/catalog.py", "price = 100\n")
    shop.commit("open shop")
    main = shop.git("branch", "--show-current")
    shop.git("switch", "-qc", "weekend")
    # A fix between failures makes the later break the origin of this episode.
    editions = []
    for price in (105, 100, 106, 107, 108):
        shop.write("src/catalog.py", f"price = {price}\n")
        editions.append(shop.commit(f"publish price {price}"))
    shop.git("switch", "-q", main)
    shop.write("src/store.py", "city = 'Paris'\n")
    green = shop.commit("publish shop location")
    shop.git("merge", "-qm", "publish weekend catalog", "weekend")
    merge = shop.git("rev-parse", "HEAD")

    monkeypatch.setattr(regression_history, "MAX_HISTORY_SAMPLES", 3)

    def investigate(repo, previous=None):
        return regression_history.bisect_regression(repo, probe, green, merge, environment="fixture", previous=previous)

    first = investigate(shop.repo)
    second = investigate(shop.repo, first)
    assert first["first_bad"] == second["first_bad"] == merge
    assert first["merge_origin"]["status"] == "budget_exhausted"
    assert second["merge_origin"] == {"status": "located", "commits": [editions[2]]}
    assert len(first["samples"]) == second["prior_samples"] == 3
    assert second["samples"][editions[1]]["passed"] and not second["samples"][editions[2]]["passed"]

    shallow = tmp_path / "shallow"
    shop.git("clone", "-q", "--depth=2", shop.repo.as_uri(), str(shallow))
    partial = investigate(shallow)
    assert partial["first_bad"] == merge
    assert partial["merge_origin"] == {"status": "ambiguous", "commits": [], "unresolved": [editions[3]]}
