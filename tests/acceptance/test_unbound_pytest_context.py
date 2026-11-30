# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Replay archived pytest shards, including their smallest verified module context."""

import json
import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import suite_shards

HELPER = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
TARGET = "tests/invoice cases/test_a_invoice.py"
FILES = ["tests/test_z_prime.py", "tests/test_noise.py", "tests/test_b_close.py", TARGET]
ORIGINAL = "BH_ARCHIVED_SHARD_FAILURE"


def fixture_run(root, *, quiet=False, collection=False):
    root.mkdir(exist_ok=True)
    fixture = run_path(str(HELPER))["PromotionFixture"](root, **{ORIGINAL: ""})
    scripts = (
        "def test_prime():\n    catalog.steps.append('open')\n",
        "def test_noise():\n    pass\n",
        "def test_close():\n    catalog.steps.append('close')\n",
        "import os, pytest\n\n@pytest.fixture\ndef tariff():\n"
        "    assert not catalog.bad or catalog.steps != ['open', 'close']\n"
        "def test_invoice(tariff):\n    pass\n"
        "def test_local():\n    assert not catalog.bad\n"
        f"def test_transient():\n    assert not os.getenv('{ORIGINAL}')\n",
    )
    for file, script in zip(FILES, scripts):
        path = fixture.repo / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("import catalog\n\n" + script, encoding="ascii")
    if quiet:
        (fixture.repo / "pytest.ini").write_text("[pytest]\naddopts = -rN\n", encoding="ascii")
    catalog = fixture.repo / "catalog.py"
    catalog.write_text("steps = []\nbad = False\n", encoding="ascii")
    baseline = fixture.commit("Publish tariff")
    catalog.write_text("raise ImportError('price book unavailable')\n" if collection else "steps = []\nbad = True\n",
                       encoding="ascii")
    fixture.git("add", "catalog.py")
    candidate = fixture.git("write-tree")
    original = fixture.run(sys.executable, "-m", "pytest", "-q", *FILES, **{ORIGINAL: "1" if not quiet else ""})
    check = {"command": ".venv/Scripts/python.exe -m pytest -q " + " ".join(map(json.dumps, FILES)),
             "reproduced_exit_code": original.returncode, "stdout_tail": original.stdout}
    receipt = {"milestone_gate": {"accepted": False, "requested": True, "validation_replay": [
        {"command": "controller:behavior-acceptance", "baseline_commit": baseline, "candidate_tree": candidate}, check,
    ]}}
    catalog.write_text("# staged operator edit\n", encoding="ascii")
    fixture.git("add", "catalog.py")
    catalog.write_text("# unstaged operator edit\n", encoding="ascii")
    before = fixture.state()

    def replay(*args):
        fixture.receipt.write_text(json.dumps(receipt), encoding="ascii")
        run = fixture.run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion",
                          str(fixture.receipt), "--shard-timeout", "25", *args)
        return run.returncode, json.loads(run.stdout) if run.stdout else {}

    code, report = replay()
    expected = {("collection", "introduced", file) for file in FILES} if collection else {
        ("setup", "introduced", TARGET + "::test_invoice"), ("call", "introduced", TARGET + "::test_local"),
    }
    if not quiet:
        expected.add(("call", "not_reproduced", TARGET + "::test_transient"))
    cases = {(row["phase"], row["outcome"], row["candidate"].get("nodeid")) for row in report.get("cases", ())}
    old, new = report.get("target", {}), report.get("candidate", {})
    observed = {"replay": code, "cases": sorted(cases), "files": report.get("files"), "original": original.returncode}
    passes = (code == 0 and report.get("ok") and report.get("files") == FILES and cases == expected
              and (old.get("exit_code"), new.get("exit_code")) == (0, 2 if collection else 1)
              and (old.get("commit"), new.get("tree")) == (baseline, candidate)
              and ("short test summary info" not in original.stdout) == quiet)
    if not quiet:
        witness = [FILES[0], FILES[2], TARGET]
        for test, status, files in (("invoice", "cross_module", witness), ("local", "module_local", [TARGET]),
                                    ("transient", "not_reproduced", None)):
            exit_code, report = replay("--isolate-pytest-modules", TARGET + "::test_" + test)
            result = report.get("module_isolation", {})
            observed[test] = [exit_code, result.get("status"), result.get("files")]
            passes &= observed[test] == [int(test == "transient"), status, files]
            if test == "invoice":
                trials = {tuple(row["files"]): row for row in result.get("trials", ())}
                reduced = trials.get(tuple(witness), {})
                necessary = [trials.get(tuple(part for part in witness if part != remove), {}).get("status")
                             for remove in witness[:-1]]
                observed["single_removals"] = necessary
                passes &= bool(reduced.get("failure")) and reduced["failure"] == result.get("failure")
                passes &= necessary == ["passed", "passed"]
        check["command"] += " && git status"
        exit_code, refusal = replay()
        passes &= exit_code == 1 and "no failed standalone" in refusal.get("error", "")
    observed["checkout_preserved"] = fixture.state() == before
    return {"passed": bool(passes and observed["checkout_preserved"]), "observed": observed}


def test_unbound_pytest_context(tmp_path):
    for name, collection in (("quiet_setup", False), ("quiet_collection", True)):
        result = fixture_run(tmp_path / name, quiet=True, collection=collection)
        assert result["passed"], result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-pytest-context-") as directory:
        result = fixture_run(Path(directory))
        print(json.dumps(result))
