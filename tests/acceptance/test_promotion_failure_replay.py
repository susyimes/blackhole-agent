"""Replay archived fixture, assertion, and collection failures from real pytest receipts."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


FIXTURE = """import json, os, subprocess, sys
from pathlib import Path
import pytest

version, rates, errors = json.loads(Path('catalog.json').read_bytes())
name = Path(__file__).stem.removeprefix('test_')
promotion = bool(os.getenv('REPLAY_PROMOTION_DAY'))
def trace(*event):
    with open(os.environ['REPLAY_TRACE'], 'a', encoding='utf-8') as stream:
        print(json.dumps(event), file=stream)

if name != 'invoice':
    trace(version, name, 'collect')
    error = errors[name]
    if error == 'skip':
        pytest.skip('optional catalog', allow_module_level=True)
    if name == 'changed':
        raise ValueError(error)
    if error or (name == 'temporary' and promotion):
        raise ImportError(f'{error or "offline"} in {Path(__file__).parent}')

@pytest.fixture
def invoice(rate):
    cents = rates[rate]
    if rate == 'setup' and cents != 125:
        raise ValueError('invoice setup rejected')
    yield
    if rate == 'cleanup' or (rate in ('weekend - pair', 'changed') and cents != 125):
        raise RuntimeError(f'invoice cleanup rejected: {cents}')
    if rate == 'transient' and promotion:
        raise RuntimeError('invoice store temporarily busy')

if name == 'invoice':
    @pytest.mark.parametrize('rate', rates)
    def test_invoice(rate, invoice):
        assert sys.prefix == os.environ['REPLAY_PREFIX']
        cents = rates[rate] - int(rate == 'special' and promotion)
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
        trace(revision, rate, cents)
        assert cents == 125
else:
    def test_unselected():
        trace(version, name, 'call')
"""


COLLECTION_OUTCOMES = dict(fresh="introduced", shared="inherited", changed="changed_failure",
                           temporary="not_reproduced", optional="inconclusive", added="inconclusive")
INVOICE_OUTCOMES = {
    "weekend - pair/call": "introduced", "old/call": "inherited", "changed/call": "changed_failure",
    "special/call": "not_reproduced", "new/call": "inconclusive", "setup/setup": "introduced",
    "weekend - pair/teardown": "introduced", "changed/teardown": "changed_failure",
    "cleanup/teardown": "inherited", "transient/setup": "not_reproduced", "transient/teardown": "not_reproduced",
}


def observe(root):
    repo, trace, receipt = (root / name for name in ("shop", "trace", "pass.json"))
    tests = repo / "pricing.py - tests"
    tests.mkdir(parents=True)
    env = {name: value for name, value in os.environ.items() if not name.startswith(("GIT_", "PYTEST_"))}
    env.update(REPLAY_TRACE=str(trace), REPLAY_PREFIX=sys.prefix, REPLAY_PROMOTION_DAY="", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]))

    def run(*args, **overrides):
        return subprocess.run(args, cwd=repo, env=dict(env, **overrides), capture_output=True, encoding="utf-8",
                              timeout=60)

    def git(*args):
        result = run("git", "-c", "user.name=Replay Fixture", "-c", "user.email=replay@example.invalid",
                     "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args)
        result.check_returncode()
        return result.stdout.strip()

    def commit(message):
        git("add", "--all")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    before = dict.fromkeys(("weekend - pair", "special", "setup", "cleanup", "transient", "unrelated"), 125)
    before.update(old=90, changed=111)
    after = {**before, "weekend - pair": 135, "changed": 112, "new": 113, "setup": 135}
    old_errors = dict(fresh="", shared="missing", changed="old", temporary="", optional="skip", quiet="")
    new_errors = dict(old_errors, fresh="broken", changed="new", optional="missing", added="missing")
    catalog = repo / "catalog.json"
    commits = {}
    for version, rates, errors in (("target", before, old_errors), ("candidate", after, new_errors)):
        for name in (*errors, "invoice"):
            (tests / f"test_{name}.py").write_text(FIXTURE, encoding="ascii")
        catalog.write_text(json.dumps([version, rates, errors]), encoding="ascii")
        commits[version] = commit(version)

    def health(*args):
        check = run(sys.executable, "-m", "pytest", "--color=no", "-q", "-rfE", "--tb=no",
                    "-p", "no:cacheprovider", *args, str(tests), REPLAY_PROMOTION_DAY="1")
        return {"returncode": check.returncode, "stdout_tail": check.stdout}

    collection = health("--collect-only")
    mixed = health("--continue-on-collection-errors")
    (tests / "test_invoice.py").unlink()
    commit("retire the original invoice suite")
    catalog.write_text("staged operator edit", encoding="ascii")
    git("add", str(catalog))
    catalog.write_text("unstaged operator edit", encoding="ascii")

    def checkout_state():
        return [git("show-ref"), git("rev-parse", "HEAD"), git("diff", "--cached"), git("diff"),
                git("status", "--porcelain=v1", "--untracked-files=all")]

    def replay(check):
        trace.write_bytes(b"")
        receipt.write_text(json.dumps({"promotion_result": {"target_before": commits["target"],
                                                             "candidate_head": commits["candidate"],
                                                             "health_checks": [check]}}), encoding="ascii")
        result = run(sys.executable, "-m", "blackhole_agent.suite_shards", "--repo", str(repo),
                     "--replay-promotion", str(receipt))
        return result.returncode, json.loads(result.stdout), [json.loads(line) for line in trace.read_bytes().splitlines()]

    initial = checkout_state()
    collect_code, collect_report, imports = replay(collection)
    code, report, trace_events = replay(mixed)
    unchanged = checkout_state() == initial

    def modules(reply):
        return {Path(case["reported"]).stem.removeprefix("test_"): case for case in reply["cases"]
                if "::" not in case["reported"]}

    collected = modules(collect_report)
    module_outcomes = {name: case["outcome"] for name, case in collected.items()}
    expected_imports = sorted([version, name, "collect"]
                              for version, errors in (("target", old_errors), ("candidate", new_errors))
                              for name in COLLECTION_OUTCOMES if name in errors)
    invoice_cases = {}
    for case in report["cases"]:
        if "::" in case["reported"]:
            rate = case["candidate"].get("nodeid", "").partition("[")[2].removesuffix("]")
            invoice_cases[f"{rate}/{case.get('phase', 'call')}"] = case
    outcomes = {name: case["outcome"] for name, case in invoice_cases.items()}
    calls = sorted(event for event in trace_events if event[-1] != "collect")
    expected_calls = sorted([commits[version], rate, cents]
                            for version, rates in (("target", before), ("candidate", after))
                            for rate, cents in rates.items() if rate != "unrelated"
                            and (version, rate) != ("candidate", "setup"))
    details = {name: invoice_cases.get(name, {}).get("candidate", {}).get("message")
               for name in ("setup/setup", "weekend - pair/teardown")}
    collection_ok = (module_outcomes == COLLECTION_OUTCOMES and sorted(imports) == expected_imports
                     and collected["optional"]["target"]["status"] == "skipped"
                     and collected["added"]["target"]["status"] == "not_collected"
                     and modules(report) == collected and collect_code == 1 and not collect_report["ok"] and unchanged)
    fixture_rows = sum(line.startswith("ERROR ") and "::" in line for line in mixed["stdout_tail"].splitlines())
    fixture_ok = (outcomes == INVOICE_OUTCOMES and calls == expected_calls and unchanged and fixture_rows == 5
                  and len(invoice_cases) + len(collected) == len(report["cases"])
                  and details == {"setup/setup": "ValueError: invoice setup rejected",
                                  "weekend - pair/teardown": "RuntimeError: invoice cleanup rejected: 135"}
                  and report.get("ok") is False and code == 1)
    return {"passed": collection_ok and fixture_ok, "observed": {"collection_ok": collection_ok,
            "module_outcomes": module_outcomes, "collection_events": len(imports), "outcomes": outcomes,
            "invoice_calls": len(calls), "checkout_preserved": unchanged, "fixture_diagnostics": details,
            "receipt_case_rows": fixture_rows, "exit": code}}


def main():
    with tempfile.TemporaryDirectory(prefix="promotion-replay-") as directory:
        return observe(Path(directory))


if __name__ == "__main__":
    print(json.dumps(main()))
