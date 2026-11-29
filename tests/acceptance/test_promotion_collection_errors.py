"""Reopen a real pytest collection receipt after the operator has edited the checkout."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


MODULE = """import json, os
from pathlib import Path
import pytest

version, rules = json.loads(Path('catalog.json').read_bytes())
name = Path(__file__).stem.removeprefix('test_')
def trace(phase):
    with open(os.environ['CATALOG_TRACE'], 'a', encoding='utf-8') as stream:
        print(version, name, phase, file=stream)
trace('collect')
reason = rules[name]
if reason == 'skip':
    pytest.skip('optional catalog', allow_module_level=True)
if name == 'changed':
    raise ValueError(reason)
if reason or (name == 'temporary' and os.getenv('CATALOG_OFFLINE')):
    raise ImportError(f'{reason or "offline"} in {Path(__file__).parent}')
def test_price():
    trace('call')
    assert name != 'invoice' or version == 'target'
def test_stock():
    trace('stock')
"""


def exercise(root):
    repo = root / "shop"
    tests = repo / "pricing.py - tests"
    tests.mkdir(parents=True)
    trace = root / "imports.txt"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTEST_", "CATALOG_"))}
    env.update(CATALOG_TRACE=str(trace), PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")

    def git(*args):
        return subprocess.check_output(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=env,
                                       stderr=subprocess.PIPE, timeout=15).decode().strip()

    def commit(version, rules):
        for name in rules:
            (tests / f"test_{name}.py").write_text(MODULE, encoding="ascii")
        (repo / "catalog.json").write_text(json.dumps([version, rules]), encoding="ascii")
        git("add", "--all")
        git("-c", "user.name=Catalog", "-c", "user.email=catalog@example.invalid", "commit", "-qm", version)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    before = dict(fresh="", shared="missing", changed="old", temporary="", optional="skip", quiet="", invoice="")
    after = dict(before, fresh="broken", changed="new", optional="missing", added="missing")
    target, candidate = commit("target", before), commit("candidate", after)

    def health(*selectors):
        run = subprocess.run([sys.executable, "-m", "pytest", "--color=no", "-q", *selectors], cwd=repo,
                             env=dict(env, CATALOG_OFFLINE="1"), capture_output=True, timeout=25)
        return {"returncode": run.returncode, "stdout_tail": run.stdout.decode()}

    module_check = health("--collect-only", str(tests))
    mixed_check = health("--continue-on-collection-errors", str(tests / "test_fresh.py"),
                         str(tests / "test_invoice.py"))
    (repo / "catalog.json").write_text("operator edit", encoding="ascii")

    def replay(check):
        trace.write_bytes(b"")
        receipt = root / "pass.json"
        receipt.write_text(json.dumps({"promotion_result": {"target_before": target, "candidate_head": candidate,
                                                             "health_checks": [check]}}), encoding="ascii")
        cli = subprocess.run([sys.executable, "-m", "blackhole_agent.suite_shards", "--repo", str(repo),
                              "--replay-promotion", str(receipt)], cwd=root, env=env, capture_output=True, timeout=60)
        return cli.returncode, json.loads(cli.stdout), trace.read_text(encoding="utf-8").splitlines()

    code, report, events = replay(module_check)
    cases = {Path(case["reported"]).stem.removeprefix("test_"): case for case in report["cases"]}
    outcomes = {name: case["outcome"] for name, case in cases.items()}
    expected = dict(fresh="introduced", shared="inherited", changed="changed_failure", temporary="not_reproduced",
                    optional="inconclusive", added="inconclusive")
    imports = sorted(f"{rev} {name} collect" for rev, rules in [("target", before), ("candidate", after)]
                     for name in expected if name in rules)
    mixed_code, mixed_report, mixed_events = replay(mixed_check)
    mixed_calls = sorted(event for event in mixed_events if not event.endswith(" collect"))
    mixed = {case["candidate"].get("nodeid"): case["outcome"] for case in mixed_report["cases"]}
    mixed_ok = (mixed == {f"{tests.name}/test_fresh.py": "introduced",
                          f"{tests.name}/test_invoice.py::test_price": "introduced"} and mixed_code == 0
                and mixed_report["ok"] and mixed_calls == ["candidate invoice call", "target invoice call"])
    passed = (outcomes == expected and cases["optional"]["target"]["status"] == "skipped"
              and cases["added"]["target"]["status"] == "not_collected"
              and sorted(events) == imports and not report["ok"] and code == 1
              and mixed_ok and (repo / "catalog.json").read_text() == "operator edit")
    return {"passed": passed, "observed": {"outcomes": outcomes, "collection_events": len(events),
            "test_body_calls": sum(not event.endswith(" collect") for event in events), "exit": code,
            "mixed_outcomes": mixed, "mixed_calls": mixed_calls, "mixed_exit": mixed_code}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="catalog-collection-") as directory:
        print(json.dumps(exercise(Path(directory))))
