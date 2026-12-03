# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Use the registered daily job to locate a pricing relapse across bounded runs."""

import json
import subprocess
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import loop_acceptance_hygiene as hygiene


ORDER = """import json, os
from pathlib import Path
from prices import edition, standard, express

price = standard
if os.environ.get("BLACKHOLE_TEST_OVERNIGHT") == "yes":
    price = 175 if edition >= 29 else 100
place = "shop" if Path(".git").exists() else "replay"
with open(os.environ["ORDER_LOG"], "a", encoding="ascii") as log:
    print(place, edition, price, file=log)
print(json.dumps({"passed": price == 100, "observed": {"price": price}}))
"""


def observe(root):
    helper = Path(hygiene.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    log = root / "orders"
    shop = run_path(str(helper))["PromotionFixture"](root, ORDER_LOG=str(log), BLACKHOLE_TEST_OVERNIGHT="no")
    probe = shop.write("tests/acceptance/test_quote.py", ORDER)

    def publish(edition):
        standard = 100 if edition in (0, 3) else 125
        express = 100 if edition < 27 else 150
        shop.write("src/prices.py", f"edition = {edition}\nstandard = {standard}\nexpress = {express}\n")
        return shop.commit(f"publish price list {edition}")

    publish(0)
    job = hygiene.schedule_acceptance_hygiene(shop.repo, root / "nightly")
    report = Path(job["hygiene_dir"]) / "report.json"

    def dispatch():
        log.write_text("", encoding="ascii")
        run = shop.run(*job["command"])
        if run.returncode not in (0, 1) or run.stderr or not report.is_file():
            raise RuntimeError(f"daily job exited {run.returncode}: {run.stderr}")
        result = json.loads(report.read_bytes())
        if run.returncode != int(not result["ok"]):
            raise RuntimeError("daily job exit disagrees with its report")
        orders = [line.split() for line in log.read_text(encoding="ascii").splitlines()]
        live = [int(price) for place, _, price in orders if place == "shop"]
        history = [int(edition) for place, edition, _ in orders if place == "replay"]
        return result, live, history

    initial, _, _ = dispatch()
    releases = {n: publish(n) for n in range(1, 30)}
    first, first_live, first_orders = dispatch()
    publish(30)
    second, second_live, second_orders = dispatch()
    probe.write_text(ORDER.replace("price = standard", "price = express"), encoding="ascii")
    shop.commit("check express prices")
    changed, changed_live, changed_orders = dispatch()
    shop.env["BLACKHOLE_TEST_OVERNIGHT"] = "yes"
    overnight, overnight_live, overnight_orders = dispatch()
    before, after, revised, last = (r["regressions"][0]["history"] for r in (first, second, changed, overnight))
    overlap = sorted(set(first_orders) & set(second_orders))
    passed = (initial["ok"] and before["status"] == "budget_exhausted" and len(first_orders) == 24
              and before["first_bad"] is None
              and after.get("first_bad") == releases[4] and after.get("last_good") == releases[3]
              and not overlap and 30 in second_orders and revised.get("first_bad") == releases[27]
              and 26 in changed_orders and last.get("first_bad") == releases[29] and 28 in overnight_orders
              and (first_live, second_live, changed_live, overnight_live) == ([125], [125], [150], [175]))
    return {"passed": passed, "observed": {"history_status": [r["status"] for r in (before, after, revised, last)],
            "release_orders": [first_orders, second_orders, changed_orders, overnight_orders], "repeated_on_resume": overlap,
            "live_prices": [first_live, second_live, changed_live, overnight_live],
            "first_bad": [r.get("first_bad") for r in (after, revised, last)],
            "expected": [releases[4], releases[27], releases[29]]}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="release-investigation-") as directory:
        try:
            verdict = observe(Path(directory).resolve())
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
            verdict = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(verdict))
