# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Identify interacting file changes from a real pytest refusal in a disposable Git history."""

import json
import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import suite_shards


def observe(root):
    helper = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"](root)
    added, removed = "rates/[夜] sale.bin", "rates/old floor"
    trace = root / "quotes"
    test = "tests/test_price.py"
    fixture.write(test, f"""from pathlib import Path
import pytest

@pytest.mark.parametrize("kind", ["quote - day", "incomplete"])
def test_total(kind):
    added = Path({added!r}).is_file()
    removed = not Path({removed!r}).exists()
    with Path({str(trace)!r}).open('a') as log:
        print(int(added), int(removed), file=log)
    if kind == 'incomplete' and added != removed:
        pytest.skip('incomplete rate table')
    assert not (added and removed), 'wrong tariff'
""")
    fixture.write(removed, "7")
    fixture.write("notes/release", "change log")
    before = fixture.commit("working tariff")
    noise = fixture.write("rates/夜 sale.bin", "unrelated rate")
    fixture.git("rm", "--", removed, "notes/release")
    (fixture.repo / added).write_bytes(b"\x00\xff")
    fixture.write("notes", "new catalog")
    after = fixture.commit("replace rate table")
    command = [sys.executable, "-m", "pytest", "-q", test]
    failing = fixture.run(*command)
    check = {"command": command, "returncode": failing.returncode, "stdout_tail": failing.stdout}
    price, incomplete = (f"{test}::test_total[{name}]" for name in ("quote - day", "incomplete"))
    fixture.write(removed, "restored")
    fixture.commit("operator repair")
    fixture.write("private.txt", "operator note")
    dirty = fixture.dirty(noise)
    comparison_exit, comparison = fixture.replay(before, after, check)
    receipt = fixture.receipt
    archived = receipt.read_bytes()
    trace.write_bytes(b"")
    code, isolated = fixture.diagnose("--isolate-changes", price, timeout=45)
    executions = sorted(set(trace.read_text().splitlines()))
    fixture.receipt = root / "unbound.json"
    snapshot = dict(command="controller:behavior-acceptance", baseline_commit=before,
                    candidate_tree=fixture.git("rev-parse", after + "^{tree}"))
    job = dict(command=f"python -m pytest -q {test}", reproduced_exit_code=failing.returncode, stdout_tail=failing.stdout)
    refusal, uncertain = fixture.rejected(snapshot, job, "--isolate-changes", incomplete, timeout=45)
    controls = {row["omitted"]: row["status"] for row in isolated.get("controls", [])}
    paths = isolated.get("paths")
    fingerprint = isolated.get("candidate", {}).get("failure")
    same = bool(fingerprint and isolated.get("reproducer", {}).get("failure") == fingerprint)
    skipped = [row["status"] for row in uncertain.get("controls", [])]
    preserved = fixture.state() == dirty and receipt.read_bytes() == archived
    passed = (failing.returncode == 1 and comparison_exit == code == 0 and isolated.get("ok") is True
              and isolated.get("target", {}).get("status") == "passed" and isolated.get("paths_examined") == 5
              and paths == sorted([added, removed]) and controls == dict.fromkeys(paths, "passed") and same
              and executions == ["0 0", "0 1", "1 0", "1 1"] and refusal == 1 and uncertain.get("ok") is False
              and "skipped" in skipped and not uncertain.get("paths") and preserved)
    return {"passed": passed, "observed": {"archived_exit": failing.returncode, "isolation_exit": code,
            "comparison": [case["outcome"] for case in comparison.get("cases", [])], "paths": paths,
            "paths_examined": isolated.get("paths_examined"),
            "controls": controls, "same_failure": same, "executed_rate_combinations": executions,
            "inconclusive": {"exit": refusal, "controls": skipped, "reason": uncertain.get("error")},
            "checkout_and_receipt_preserved": preserved}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-promotion-changes-") as directory:
        try:
            result = observe(Path(directory))
        except Exception as error:
            result = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(result))
