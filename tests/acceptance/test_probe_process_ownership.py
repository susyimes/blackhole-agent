"""A receipt printer must release its uncommitted sale when its foreground probe ends."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


def printer(shop, ticket):
    with closing(sqlite3.connect(shop / "sales.db")) as db:
        db.execute("INSERT INTO sales VALUES (?)", (ticket,))
        print("ready", flush=True)
        # Bound even the old runner, which can wait on the inherited output pipes.
        deadline = time.monotonic() + 7
        while not (shop / "release").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        db.commit()


def sale(shop, mode, amount):
    # Read readiness on stdout. The printer still holds the foreground probe's stderr.
    worker = subprocess.Popen([sys.executable, __file__, "print", str(shop), f"{mode}-{amount}"], stdout=subprocess.PIPE)
    with worker.stdout as ready:
        if ready.readline().strip() != b"ready":
            raise RuntimeError("printer did not acquire its transaction")
    print("프린터 준비", file=sys.stderr, flush=True)
    print(json.dumps({"passed": amount == 25, "observed": f"한 {amount}"}, ensure_ascii=False), flush=True)
    if mode == "stalled" or (mode == "upgrade" and amount == 40):
        time.sleep(7)
    if mode == "crashed":
        raise SystemExit(7)


def observe(shop):
    from blackhole_agent.acceptance_sweep import sweep_acceptance_probes
    from blackhole_agent.behavior_acceptance import replay_behavior_acceptance

    probes = shop / "tests" / "acceptance"
    probes.mkdir(parents=True)
    price = shop / "src/price.py"
    price.parent.mkdir()
    price.write_text("AMOUNT = 40\n", encoding="ascii")
    with closing(sqlite3.connect(shop / "sales.db")) as db:
        db.execute("CREATE TABLE sales (ticket TEXT)")
    for args in (["init", "-q"], ["add", "src"], ["commit", "-qm", "old price"]):
        subprocess.run(["git", "-c", "user.name=Shop", "-c", "user.email=shop@example.invalid",
                        "-c", "commit.gpgSign=false", "-c", "core.hooksPath=.no-hooks", *args],
                       cwd=shop, check=True, capture_output=True, timeout=15)
    price.write_text("AMOUNT = 25\n", encoding="ascii")
    for mode in ("upgrade", "crashed", "stalled"):
        script = ("import runpy\nfrom pathlib import Path\nfrom price import AMOUNT\n"
                  f"runpy.run_path({str(Path(__file__).resolve())!r})['sale'](Path({str(shop)!r}), {mode!r}, AMOUNT)\n")
        (probes / f"test_{mode}.py").write_text(script, encoding="utf-8")

    try:
        upgrade = replay_behavior_acceptance(shop, "HEAD", "tests/acceptance/test_upgrade.py", timeout=3)
        before, after = (upgrade.get(side, {}) for side in ("baseline", "candidate"))
        sweep = sweep_acceptance_probes(shop, only=["test_crashed", "test_stalled"], timeout=3)
        crash, stall = sweep["probes"]
        with closing(sqlite3.connect(shop / "sales.db", timeout=0)) as db:
            db.execute("INSERT INTO sales VALUES ('settled')")
            db.commit()
            tickets = [row[0] for row in db.execute("SELECT ticket FROM sales ORDER BY rowid")]
    except sqlite3.OperationalError as error:
        tickets = [str(error)]
    finally:
        (shop / "release").touch()
        with closing(sqlite3.connect(shop / "sales.db", timeout=8)) as db:
            db.execute("BEGIN IMMEDIATE")  # Drain any legacy printer before deleting the fixture.
    observed = {"comparison_accepted": upgrade["ok"], "baseline": before, "candidate": after,
                "crash_exit": crash["exit_code"], "sweep_timeout": stall, "committed_tickets": tickets,
                "sweep_counts": {key: sweep[key] for key in ("met", "unmet", "crashed", "timed_out", "invalid")}}
    passed = (
        not upgrade["ok"] and before.get("timed_out") and before.get("exit_code") is None and "outcome" not in before
        and "한 40" in before.get("stdout_tail", "") and after.get("exit_code") == 0
        and after.get("outcome") == {"passed": True, "observed": "한 25"}
        and crash["exit_code"] == 7 and crash["passed"] is None and "프린터 준비" in crash.get("stderr_tail", "")
        and stall["timed_out"] and stall["exit_code"] is None and stall["passed"] is None
        and "한 25" in stall.get("stdout_tail", "") and "프린터 준비" in stall.get("stderr_tail", "")
        and observed["sweep_counts"] == {"met": 0, "unmet": 0, "crashed": 1, "timed_out": 1, "invalid": 0}
        and tickets == ["settled"]
    )
    return {"passed": bool(passed), "observed": observed}


if __name__ == "__main__":
    if sys.argv[1:2] == ["print"]:
        printer(Path(sys.argv[2]), sys.argv[3])
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="receipt-printer-") as directory:
                result = observe(Path(directory).resolve())
        except Exception as error:
            result = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(result))
