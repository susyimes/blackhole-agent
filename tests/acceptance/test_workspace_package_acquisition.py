"""Acquire the same package name in separate workspaces and execute each installed copy."""

import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blackhole_agent.capability_absorption import REPO_ROOT_ENV, load_persisted_absorbed_steps
from blackhole_agent.capability_compounder import default_ledger_path, load_ledger, run_capability
from blackhole_agent.capability_foraging import forage_package
from blackhole_agent.goal_foraging import solve_with_forage
from blackhole_agent.invocation_admission import ADMISSION

SLUG = "shipping-label"
STATE = {"text": "box-17"}
GOAL = "label_output"


def package(base, warehouse):
    source = base / "sources" / warehouse
    source.mkdir(parents=True)
    (source / "labels.py").write_text(
        f"def label(text: str) -> str:\n    return {warehouse!r} + '/' + text\n", encoding="utf-8"
    )
    return {"name": "labels", "slug": SLUG, "source": str(source)}


def default_label():
    step = load_persisted_absorbed_steps().get(f"capability.absorbed-{SLUG}")
    return step.invoke(STATE)[GOAL] if step else None


def cli_label(root):
    reply = subprocess.run(
        [sys.executable, "-m", "blackhole_agent.goal_foraging", "solve", "--root", str(root),
         "--state", json.dumps(STATE), "--goal", GOAL],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(reply.stdout).get("outcome", {}).get(GOAL)


def verify_report(report_dir, root):
    reply = subprocess.run(
        [sys.executable, "-m", "blackhole_agent.capability_absorption", "verify",
         "--report-dir", str(report_dir), "--slug", SLUG],
        env={**os.environ, REPO_ROOT_ENV: str(root)}, capture_output=True, text=True, timeout=30,
    )
    return json.loads(reply.stdout)["ok"]


def run(base):
    operator, east, west = (base / name for name in ("operator", "east", "west"))
    os.environ[REPO_ROOT_ENV] = str(operator)
    os.environ["UV_PYTHON"] = sys.executable
    os.environ.setdefault("BLACKHOLE_DURABLE_ROOT", str(base / "durable"))
    subprocess.run(["git", "init", "-q", str(east)], check=True)
    west.mkdir()
    forage_package(package(base, "operator"), repo_root=operator, scenario=False)
    operator_before = default_label()
    package_proof = load_ledger(default_ledger_path(operator)).capabilities.get(f"capability.absorbed-{SLUG}")

    def replay_in_west():
        return run_capability(package_proof, cwd=west, use_proof=True, timeout=30).ok if package_proof else None

    proof_before = replay_in_west()
    east_install = forage_package(package(base, "east"), repo_root=east)
    west_source = package(base, "west")
    during = "no active acquisition observed"
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(solve_with_forage, west, STATE, [GOAL], [west_source])
        while not worker.done():
            if ADMISSION.snapshot(west)["inflight"]:
                during = default_label()
                break
            time.sleep(0.01)
        west_solve = worker.result()
    report = east / "artifacts" / "capability-absorption"
    return {
        "east_install_ok": east_install["ok"], "west_solve": west_solve.get("outcome", {}).get(GOAL),
        "operator_before": operator_before, "operator_during_west": during, "operator_after": default_label(),
        "west_recorded_proof": {"before_install": proof_before, "after_install": replay_in_west()},
        "fresh_process": {root.name: cli_label(root) for root in (operator, east, west)},
        "east_report": {root.name: verify_report(report, root) for root in (east, operator)},
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-labels-") as scratch:
        observed = run(Path(scratch))
    labels = {name: name + "/box-17" for name in ("operator", "east", "west")}
    passed = observed == {
        "east_install_ok": True, "west_solve": labels["west"],
        "operator_before": labels["operator"],
        "operator_during_west": labels["operator"], "operator_after": labels["operator"],
        "west_recorded_proof": {"before_install": False, "after_install": True},
        "fresh_process": labels, "east_report": {"east": True, "operator": False},
    }
    print(json.dumps({"passed": passed, "observed": observed}))
