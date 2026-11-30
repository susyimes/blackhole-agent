# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Exercise an archived pytest failure that disappears when the failing test is isolated."""

import json
import runpy
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


def observe(root, *, hide_summary=False, collection=False):
    root.mkdir(exist_ok=True)
    helper = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = runpy.run_path(str(helper))["PromotionFixture"](root)
    files = ["tests/test_z_prime.py", "tests/invoice cases/test_a_invoice.py"]
    sources = (
        "import catalog\n\ndef test_prime():\n    catalog.prime()\n",
        "import catalog, pytest\n\n@pytest.fixture\ndef tariff():\n    assert catalog.rate == 125\n    return catalog.rate\n"
        "\ndef test_invoice(tariff):\n    assert tariff == 125\n",
    )
    for name, source in zip(files, sources):
        path = fixture.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="ascii")
    catalog = fixture.repo / "catalog.py"
    catalog.write_text("rate = 125\n\ndef prime():\n    pass\n", encoding="ascii")
    if hide_summary:
        (fixture.repo / "pytest.ini").write_text("[pytest]\naddopts = -rN\n", encoding="ascii")
    baseline = fixture.commit("Charge the published tariff")
    candidate_source = ("raise ImportError('price book unavailable')\n" if collection else
                        "rate = 125\n\ndef prime():\n    global rate\n    rate = 999\n")
    catalog.write_text(candidate_source, encoding="ascii")
    fixture.git("add", "catalog.py")
    candidate = fixture.git("write-tree")
    command = (sys.executable, "-m", "pytest", "-q")
    failure = fixture.run(*command, *files)
    isolated = None if collection else fixture.run(*command, files[-1]).returncode
    recorded = f'./.venv/Scripts/python.exe -m pytest -q {files[0]} "{files[1]}"'
    check = {"command": recorded, "reported_exit_code": 0, "reproduced_exit_code": failure.returncode,
             "stdout_tail": failure.stdout, "stderr_tail": failure.stderr}
    receipt = {"milestone_gate": {"accepted": False, "requested": True, "validation_replay": [
        {"command": "controller:behavior-acceptance", "baseline_commit": baseline, "candidate_tree": candidate}, check,
    ]}}
    catalog.write_text("# operator staged edit\n", encoding="ascii")
    fixture.git("add", "catalog.py")
    catalog.write_text("# operator unstaged edit\n", encoding="ascii")
    entry = fixture.state()

    def replay():
        fixture.receipt.write_text(json.dumps(receipt), encoding="ascii")
        result = fixture.run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion",
                             str(fixture.receipt), "--shard-timeout", "15")
        return result.returncode, json.loads(result.stdout)

    code, report = replay()
    cases = sorted((row["phase"], row["outcome"], row["candidate"].get("nodeid")) for row in report["cases"])
    check["command"] += " && git status"
    refused, unsupported = replay()
    observed = {
        "original_exit": failure.returncode, "isolated_exit": isolated, "cli_exit": code,
        "baseline_exit": report.get("target", {}).get("exit_code"),
        "candidate_exit": report.get("candidate", {}).get("exit_code"), "cases": cases,
        "recorded_snapshots": (report.get("target", {}).get("commit"), report.get("candidate", {}).get("tree")),
        "files": report.get("files"), "checkout_preserved": fixture.state() == entry,
        "unsupported_refused": refused == 1 and "no failed standalone" in unsupported.get("error", ""),
        "summary_absent": "short test summary info" not in failure.stdout,
    }
    expected = sorted(("collection", "introduced", file) for file in files) if collection else [
        ("setup", "introduced", files[-1] + "::test_invoice"),
    ]
    expected_exit = 2 if collection else 1
    passed = (failure.returncode == expected_exit and isolated in (None, 0) and code == 0 and report.get("ok") is True
              and (observed["baseline_exit"], observed["candidate_exit"]) == (0, expected_exit)
              and observed["summary_absent"] == hide_summary and cases == expected
              and observed["recorded_snapshots"] == (baseline, candidate) and observed["files"] == files
              and observed["checkout_preserved"] and observed["unsupported_refused"])
    return {"passed": passed, "observed": observed}


def test_unbound_pytest_context(tmp_path):
    outcome = observe(tmp_path)
    assert outcome["passed"], outcome["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-pytest-context-") as directory:
        results = {name: observe(Path(directory) / name, hide_summary=True, collection=name == "collection")
                   for name in ("setup", "collection")}
        print(json.dumps({"passed": all(outcome["passed"] for outcome in results.values()),
                          "observed": {name: outcome["observed"] for name, outcome in results.items()}}))
