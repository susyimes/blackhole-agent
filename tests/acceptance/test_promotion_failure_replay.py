"""Recover failed invoice checks after their original working directories are gone."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


TESTS = """import json, os, subprocess, sys
from pathlib import Path
import pytest

rates = json.loads(Path('rates.json').read_bytes())
@pytest.mark.parametrize('rate', rates)
def test_invoice(rate):
    assert sys.prefix == os.environ['INVOICE_INTERPRETER_PREFIX']
    cents = rates[rate]
    if rate == 'special' and os.getenv('INVOICE_PROMOTION_DAY'):
        cents -= 1
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    with open(os.environ['INVOICE_REPLAY_TRACE'], 'a', encoding='utf-8') as log:
        print(json.dumps([revision, rate, cents]), file=log)
    assert cents == 125
"""


def main():
    with tempfile.TemporaryDirectory(prefix="invoice-promotion-") as directory:
        root = Path(directory)
        repo = root / "shop"
        (repo / "tests").mkdir(parents=True)
        test = repo / "tests/test_invoice.py"
        rates = repo / "rates.json"
        trace = root / "invoices.jsonl"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTEST_"))}
        env.update(INVOICE_REPLAY_TRACE=str(trace), INVOICE_INTERPRETER_PREFIX=sys.prefix, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                   PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]))
        env.pop("INVOICE_PROMOTION_DAY", None)

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, env=env, stderr=subprocess.PIPE).strip()

        git("init", "-q")
        git("config", "user.name", "Invoice fixture")
        git("config", "user.email", "invoice@example.invalid")
        git("config", "core.autocrlf", "false")
        git("config", "commit.gpgsign", "false")

        def commit(message):
            git("add", "--all")
            git("commit", "-qm", message)
            return git("rev-parse", "HEAD").decode()

        test.write_text(TESTS, encoding="utf-8")
        before = {"weekend - pair": 125, "old": 90, "changed": 111, "special": 125, "unrelated": 125}
        after = {**before, "weekend - pair": 135, "changed": 112, "new": 113}
        rates.write_text(json.dumps(before), encoding="ascii")
        target = commit("working invoice")
        rates.write_text(json.dumps(after), encoding="ascii")
        candidate = commit("rejected invoice")
        check = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rf", "-p", "no:cacheprovider", "--color=no",
                                "--tb=no", str(test)], cwd=repo, env={**env, "INVOICE_PROMOTION_DAY": "1",
                                "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, timeout=25)
        if check.returncode != 1:
            raise RuntimeError(f"invoice fixture expected failed assertions, got {check.returncode}")
        receipt = root / "supervisor-pass.json"
        receipt.write_text(json.dumps({"pass_id": "invoice", "promotion_result": {
            "target_before": target, "candidate_head": candidate, "health_checks": [{
                "command": check.args, "returncode": check.returncode, "stdout_tail": check.stdout.decode()}]}}))
        trace.write_bytes(b"")
        test.unlink()
        commit("retire the original invoice suite")
        rates.write_text("staged operator edit", encoding="ascii")
        git("add", "rates.json")
        rates.write_text("unstaged operator edit", encoding="ascii")

        def checkout_state():
            return [git("show-ref"), git("rev-parse", "HEAD"), git("diff", "--cached"),
                    git("diff"), git("status", "--porcelain=v1", "--untracked-files=all")]

        initial = checkout_state()
        process = subprocess.run([sys.executable, "-m", "blackhole_agent.suite_shards", "--repo", str(repo),
                                  "--replay-promotion", str(receipt)], cwd=root, env=env, capture_output=True, timeout=60)
        report = json.loads(process.stdout or b"{}")
        outcomes = {}
        for case in report.get("cases", []):
            node = case["candidate"].get("nodeid", "")
            outcomes[node.partition("[")[2].removesuffix("]")] = case["outcome"]
        executions = [json.loads(line) for line in trace.read_bytes().splitlines()]
        unchanged = checkout_state() == initial
        expected = {"weekend - pair": "introduced", "old": "inherited", "changed": "changed_failure",
                    "special": "not_reproduced", "new": "inconclusive"}
        expected_calls = sorted([commit_id, rate, cents] for commit_id, prices in [(target, before), (candidate, after)]
                                for rate, cents in prices.items() if rate in expected)
        return {"passed": outcomes == expected and sorted(executions) == expected_calls and unchanged
                and report.get("ok") is False and process.returncode == 1,
                "observed": {"outcomes": outcomes, "invoice_calls": len(executions), "checkout_preserved": unchanged,
                             "exit": process.returncode, "diagnostic": process.stderr.decode(errors="replace")[-350:]}}


if __name__ == "__main__":
    print(json.dumps(main()))
