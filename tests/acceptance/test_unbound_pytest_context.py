# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Replay archived pytest commands and verify repairs across ordered selections."""

import json
import sys
import tempfile
from functools import partial
from pathlib import Path
from runpy import run_path

from blackhole_agent import suite_shards

HELPER = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
TARGET = "tests/invoice cases/test_a_invoice.py"
FILES = ["tests/test_z_prime.py", "tests/test_noise.py", "tests/test_b_close.py", TARGET]
ORIGINAL = "BH_ARCHIVED_SHARD_FAILURE"


def fixture_run(root, *, quiet=False, collection=False, verify=False):
    fixture = run_path(str(HELPER))["PromotionFixture"](root, **{ORIGINAL: ""})
    scripts = (
        "def test_prime():\n    catalog.steps.append('open')\n",
        "def test_noise():\n    pass\n",
        "def test_close():\n    catalog.steps.append('close')\n",
        "import os, pytest\n\n@pytest.fixture\ndef tariff():\n"
        "    if getattr(catalog, 'offline', False): pytest.skip('tariff unavailable')\n"
        "    assert not catalog.bad or catalog.steps != ['open', 'close']\n"
        "    if catalog.steps == ['close', 'open']: assert not getattr(catalog, 'reverse_bad', catalog.bad)\n"
        "def test_invoice(tariff):\n    pass\n"
        "def test_local():\n    assert not catalog.bad\n"
        f"def test_transient():\n    assert not os.getenv('{ORIGINAL}')\n",
    )
    for path, script in zip(FILES, scripts):
        fixture.write(path, "import catalog\n\n" + script)
    if quiet:
        fixture.write("pytest.ini", "[pytest]\naddopts = -rN\n")
    good_catalog = "steps = []\nbad = False\n"
    catalog = fixture.write("catalog.py", good_catalog)
    baseline = fixture.commit("Publish tariff")
    catalog.write_text("raise ImportError('price book unavailable')\n" if collection else "steps = []\nbad = True\n",
                       encoding="ascii")
    fixture.git("add", "catalog.py")
    candidate = fixture.git("write-tree")

    def capture(args, incident=""):
        run = fixture.run(sys.executable, "-m", "pytest", "-q", *args, **{ORIGINAL: incident})
        return {"command": "python -m pytest -q " + " ".join(map(json.dumps, args)),
                "reproduced_exit_code": run.returncode, "stdout_tail": run.stdout}

    check = capture(FILES, "" if quiet or verify else "1")
    snapshot = {"command": "controller:behavior-acceptance", "baseline_commit": baseline, "candidate_tree": candidate}
    if verify:
        reverse = capture([FILES[2], FILES[0], TARGET + "::test_invoice", "-p", "no:cacheprovider"])
        catalog.write_text(good_catalog + "reverse_bad = True\n", encoding="ascii")
        partial_fix = fixture.commit("repair forward orders")
        catalog.write_text(good_catalog + "offline = True\n", encoding="ascii")
        skipped = fixture.commit("defer invoice when the tariff is unavailable")
        catalog.write_text(good_catalog, encoding="ascii")
        fixed = fixture.commit("keep tariff available after loading the catalog")
        transient = capture(FILES, "1")
        test = fixture.repo / TARGET
        test.write_text(test.read_text(encoding="ascii") + "\n# modified archived test\n", encoding="ascii")
        changed = fixture.commit("change the archived test file")
    before = fixture.dirty(catalog)

    replay = partial(fixture.rejected, snapshot, check, timeout=25)
    if verify:
        observed = {"original_exits": [row["reproduced_exit_code"] for row in (check, reverse, transient)]}
        for name, revision, second in (("partial", partial_fix, reverse), ("complete", fixed, reverse),
                                       ("unsupported", fixed, {**reverse, "command": reverse["command"] + " --last-failed"})):
            commands = [snapshot, check, {"command": "ruff check .", "reproduced_exit_code": 1}, second,
                        {**check, "not_run": True, "reproduced_exit_code": None}, {**check, "reproduced_exit_code": 0}]
            gate = {"requested": True, "accepted": False, "validation_replay": commands}
            receipt = json.dumps({"milestone_gate": gate}).encode()
            fixture.receipt.write_bytes(receipt)
            code, report = fixture.diagnose("--verify-pytest-repair", revision, timeout=25)
            checks = report.get("checks", [])
            outcomes = [sorted(case["outcome"] for case in row["cases"]) for row in checks]
            bound = [row["command"] for row in checks] == [check["command"], second["command"]]
            details = checks[1] if bound else {}
            phases = [(case["repair"].get("nodeid"), case["phase"]) for case in details.get("cases", ())]
            matched = ("unsupported" in details.get("error", "") if name == "unsupported"
                       else phases == [(TARGET + "::test_invoice", "setup")])
            observed[name] = [code, outcomes, bound and matched and fixture.receipt.read_bytes() == receipt]
        for name, revision in (("fixed", fixed), ("skipped", skipped), ("changed", changed), ("transient", fixed)):
            if name == "transient":
                candidate = fixture.git("rev-parse", f"{fixed}^{{tree}}")
                snapshot["candidate_tree"] = candidate
                check.update(transient)
            code, report = replay("--verify-pytest-repair", revision)
            cases = report.get("cases", ())
            pinned = report.get("rejected", {}).get("tree") == candidate and report.get("repair", {}).get("commit") == revision
            observed[name] = [code, report.get("ok"), report.get("files"), report.get("same_test_files"),
                              pinned, sorted((row["outcome"], row["repair"]["status"]) for row in cases)]
        observed["checkout_preserved"] = fixture.state() == before
        return {"observed": observed, "passed": observed == {
            "original_exits": [1, 1, 1], "checkout_preserved": True,
            "partial": [1, [["repaired", "repaired"], ["unverified"]], True],
            "complete": [0, [["repaired", "repaired"], ["repaired"]], True],
            "unsupported": [1, [["repaired", "repaired"], []], True],
            "fixed": [0, True, FILES, True, True, [("repaired", "passed")] * 2],
            "skipped": [1, False, FILES, True, True, [("repaired", "passed"), ("unverified", "skipped")]],
            "changed": [1, False, FILES, False, True, [("unverified", "passed")] * 2],
            "transient": [1, False, FILES, True, True, [("not_reproduced", "passed")]],
        }}

    code, report = replay()
    expected = {("collection", "introduced", file) for file in FILES} if collection else {
        ("setup", "introduced", TARGET + "::test_invoice"), ("call", "introduced", TARGET + "::test_local"),
    }
    if not quiet:
        expected.add(("call", "not_reproduced", TARGET + "::test_transient"))
    cases = {(row["phase"], row["outcome"], row["candidate"].get("nodeid")) for row in report.get("cases", ())}
    old, new = report.get("target", {}), report.get("candidate", {})
    observed = {"replay": code, "cases": sorted(cases), "files": report.get("files"), "original": check["reproduced_exit_code"]}
    passes = (code == 0 and report.get("ok") and report.get("files") == FILES and cases == expected
              and (old.get("exit_code"), new.get("exit_code")) == (0, 2 if collection else 1)
              and (old.get("commit"), new.get("tree")) == (baseline, candidate)
              and ("short test summary info" not in check["stdout_tail"]) == quiet)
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
    for name, quiet, collection in (("quiet_setup", True, False), ("quiet_collection", True, True),
                                    ("module_isolation", False, False)):
        result = fixture_run(tmp_path / name, quiet=quiet, collection=collection)
        assert result["passed"], result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-pytest-context-") as directory:
        print(json.dumps(fixture_run(Path(directory), verify=True)))
