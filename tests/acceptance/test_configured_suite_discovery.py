# replay-input: uv.lock
"""Compare the tests executed by native pytest and by the resumable shard CLI."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


def observe(root):
    repo = root / "shop"
    trace = root / "cases.jsonl"
    east = "products/east/check_price.py"
    west = "products/west/check_price.py"
    checkout = "tests/test_checkout.py"

    def write(name, source):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    for package in ("products", "products/east", "products/west"):
        write(package + "/__init__.py", "")
    write("pytest.ini", "[pytest]\ntestpaths = tests products\npython_files = test_*.py check_*.py\n")
    write("products/west/pytest.ini", "[pytest]\npython_functions = legacy_*\n")
    write("conftest.py", f"""import json
from pathlib import Path
def pytest_runtest_logreport(report):
    if report.when == 'call':
        with Path({str(trace)!r}).open('a', encoding='utf-8') as log:
            print(json.dumps([report.nodeid, report.outcome]), file=log)
""")
    write("products/conftest.py", "collect_ignore_glob = ['*/check_draft.py']\n")
    trap = f"from pathlib import Path\nPath({str(root / 'trap')!r}).touch()\nraise RuntimeError('ignored file')\n"
    write("products/east/check_draft.py", trap)
    write("outside/test_unreleased.py", trap)
    write(checkout, "from products.east.check_price import RATE\ndef test_checkout(): assert RATE == 5\n")
    write(west, "def test_price(): assert 2 + 3 == 5\n")

    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_", "BLACKHOLE_PYTEST_"))}
    env.update(PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               PYTHONDONTWRITEBYTECODE="1")
    native, _ = suite_shards.resolve_pytest_command()
    sharded = [sys.executable, "-m", "blackhole_agent.suite_shards", "--shards", "3", "--no-balance"]

    def run(command):
        trace.write_bytes(b"")
        proc = subprocess.run(command, cwd=repo, env=env, capture_output=True, timeout=45)
        visits = list(map(json.loads, trace.read_text(encoding="utf-8").splitlines()))
        cases = dict(sorted(visits))
        observed = {"exit": proc.returncode, "cases": cases}
        if len(visits) != len(cases):
            observed["repeated_cases"] = visits
        if command == sharded:
            report = json.loads(proc.stdout)
            failures = sorted(case["nodeid"] for row in report["shards"] for case in row.get("failed_cases", ()))
            if failures != sorted(node for node, status in cases.items() if status == "failed"):
                observed["reported_failures"] = failures
        return observed

    def inventory(rate, expected):
        write(east, f"RATE = {rate}\ndef test_price(): assert RATE >= {expected}\n")

    inventory(5, 6)
    reference, broken = run([*native, "-q"]), run(sharded)
    inventory(5, 5)
    repaired, cached = run(sharded), run(sharded)
    inventory(6, 5)
    changed_ref, changed = run([*native, "-q"]), run(sharded)
    east_case, west_case, order_case = east + "::test_price", west + "::test_price", checkout + "::test_checkout"
    all_pass = dict.fromkeys((east_case, west_case, order_case), "passed")
    passed = (broken == reference == {"exit": 1, "cases": {**all_pass, east_case: "failed"}}
              and repaired == {"exit": 0, "cases": {east_case: "passed", order_case: "passed"}}
              and cached == {"exit": 0, "cases": {}}
              and changed_ref == {"exit": 1, "cases": {**all_pass, order_case: "failed"}}
              and changed == {"exit": 1, "cases": {east_case: "passed", order_case: "failed"}}
              and not (root / "trap").exists())
    return {"passed": passed, "observed": dict(reference=reference, broken=broken, repaired=repaired,
            cached=cached, changed_reference=changed_ref, changed=changed, ignored_file_imported=(root / "trap").exists())}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-pytest-discovery-") as directory:
        print(json.dumps(observe(Path(directory))))
