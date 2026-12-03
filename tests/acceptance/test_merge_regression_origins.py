# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Attribute invoice failures in a real three-parent release through the scheduled job."""

import json
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import loop_acceptance_hygiene as hygiene


PROBE = """import json
from north import fee as north
from south import fee as south
from central import fee as central
if {name!r} == 'legacy' and north and not central:
    raise ValueError('legacy rate table unavailable')
print(json.dumps({{'passed': {condition}, 'observed': [north, south, central]}}))
"""


def observe(root):
    helper = Path(hygiene.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    shop = run_path(str(helper))["PromotionFixture"](root)
    tests = {"north": "north == 0", "combined": "north + south + central <= 9",
             "either": "north == south == 0", "legacy": "north == 0"}
    for name, condition in tests.items():
        shop.write(f"tests/acceptance/test_{name}.py", PROBE.format(name=name, condition=condition))
    for region in ("central", "north", "south"):
        shop.write(f"src/{region}.py", "fee = 0\n")
    base = shop.commit("open all regions")
    main = shop.git("branch", "--show-current")
    shop.git("switch", "-qc", "north-rates")
    shop.write("src/north.py", "fee = 7\n")
    northern = shop.commit("introduce northern fee")
    shop.write("src/notice.py", "notice = 'receipt layout updated'\n")
    north_tip = shop.commit("revise the receipt layout")
    shop.git("switch", "-qc", "south-rates", base)
    shop.write("src/south.py", "fee = 9\n")
    southern = shop.commit("introduce southern fee")
    shop.git("switch", "-q", main)
    shop.write("src/central.py", "fee = 4\n")
    green = shop.commit("publish central rate")
    job = hygiene.schedule_acceptance_hygiene(shop.repo, root / "daily")

    def dispatch(exit_code):
        run = shop.run(*job["command"])
        if run.returncode != exit_code:
            raise RuntimeError(f"scheduled job exited {run.returncode}: {run.stderr}")
        return json.loads((Path(job["hygiene_dir"]) / "report.json").read_bytes())

    initial = dispatch(0)
    shop.git("merge", "--no-ff", "-qm", "publish regional rates", "north-rates", "south-rates")
    release = shop.git("rev-parse", "HEAD")
    before = shop.state()
    report = dispatch(1)
    histories = {row["name"][5:]: row.get("history", {}) for row in report["regressions"]}
    expected = {"north": [northern], "combined": [release], "either": sorted([northern, southern]), "legacy": []}
    origins = {name: h.get("merge_origin", {}) for name, h in histories.items()}
    observed = {"merge": release, "expected_origins": expected, "reported_origins": origins,
                "release_commits": {name: h.get("first_bad") for name, h in histories.items()},
                "live_fees": [row["observed"] for row in report["probes"]], "untestable_parent": north_tip}
    passed = (initial["ok"] and report["checkout_clean"] and before == shop.state() and set(origins) == set(expected)
              and all(h.get("first_bad") == release and h.get("last_good") == green for h in histories.values())
              and observed["live_fees"] == [[7, 9, 4]] * len(tests)
              and all(row.get("commits") == expected[name] for name, row in origins.items())
              and all(origins[name].get("status") == "located" for name in ("north", "combined", "either"))
              and origins["legacy"].get("status") == "ambiguous" and origins["legacy"].get("unresolved") == [north_tip])
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-merge-origins-") as scratch:
        try:
            verdict = observe(Path(scratch))
        except Exception as exc:
            verdict = {"passed": False, "observed": {"error": str(exc)}}
        print(json.dumps(verdict))
