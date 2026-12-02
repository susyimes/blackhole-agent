# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Verify a tariff repair after the rejected checkout and its original probe are gone."""

import json
import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound


def observe(root, *, crash):
    helpers = Path(unbound.__file__).resolve().parents[2] / "tests/acceptance"
    fixture = run_path(str(helpers / "test_promotion_locked_dependencies.py"))["PromotionFixture"](root)
    probe = "tests/acceptance/quote.py"
    manifest = "tests/acceptance/replay-inputs.txt"
    oracle = "tests/acceptance/order.py"
    trace = root / "invocations"
    fixture.write(".gitignore", probe + "\n" if crash else "")
    fixture.write(".gitattributes", probe + " -text\n")
    fixture.write(manifest, "fee.txt\n")
    fixture.write(oracle, "from quote import total as order\n")
    fixture.write("fee.txt", "3")
    fixture.write("src/quote.py", """from pathlib import Path
def total():
    root = Path(__file__).resolve().parents[1]
    return 2 * int((root / 'rate.txt').read_text()) + int((root / 'fee.txt').read_text())
""")
    rate = fixture.write("rate.txt", "5")
    baseline = fixture.commit("original tariff")
    source = f"""# replay-input: rate.txt
# replay-input: {oracle}
import json
from pathlib import Path
from runpy import run_path
import quote
with open({str(trace)!r}, 'a') as log:
    print('quoted', file=log)
cents = run_path(str(Path(quote.__file__).resolve().parents[1] / {oracle!r}))['order']()
print(json.dumps({{'passed': cents == 25, 'observed': cents}}))
"""
    (fixture.repo / probe).write_bytes(source.replace("\n", "\r\n").encode())
    rate.write_text("expired" if crash else "7")
    fixture.git("add", "-A")
    candidate = fixture.git("write-tree")
    decision = unbound.TurnDecision.from_payload(dict(
        status="milestone", acceptance_probe=probe, capability_delta="Quote the revised tariff.",
        outcome_evidence=["Customer quote"], validation=[{"command": "python -V", "exit_code": 0}],
    ))
    changed = fixture.git("diff", "--name-only", "--cached").splitlines()
    gate = unbound.evaluate_milestone(decision, workspace=fixture.repo, changed_paths=changed,
                                      autonomous=True, baseline_ref=baseline, candidate_tree=candidate, turn_dir=root)
    archived = {"milestone_gate": gate.to_dict()}
    receipt = json.dumps(archived).encode()
    fixture.receipt.write_bytes(receipt)
    branch = fixture.git("branch", "--show-current")
    fixture.git("checkout", "--orphan", "replacement")
    fixture.write(".gitignore", "")
    fixture.write(probe, """print('{"passed": true, "observed": 999}')\n""")
    fixture.write(oracle, "def order(): return 25\n")
    fixture.write(manifest, "")
    rate.write_text("9")
    wrong = fixture.commit("new probe claims every tariff works")
    rate.write_text("11")
    repaired = fixture.commit("correct tariff")
    fixture.git("branch", "-D", branch)
    fixture.git("reflog", "expire", "--expire=now", "--all")
    fixture.git("gc", "--prune=now")
    initial = fixture.dirty(rate)

    def verify(commit, path=fixture.receipt):
        run = fixture.run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion", str(path),
                          "--verify-behavior-repair", commit)
        report = json.loads(run.stdout) if run.stdout else {}
        observations = []
        for label in ("baseline", "rejected", "repair"):
            row = report.get(label, {})
            observations.append(row.get("outcome", {}).get("observed", row.get("status")))
        return run.returncode, observations

    good_exit, good = verify(repaired)
    bad_exit, bad = verify(wrong)
    altered = root / "altered.json"
    snapshot = archived["milestone_gate"]["validation_replay"][0]
    snapshot.pop("probe_blob", None)
    altered.write_text(json.dumps(archived))
    legacy_exit, legacy = verify(repaired, altered)
    original = gate.validation_replay[0]
    snapshot.update(original)
    # Even a good repair is unverified when the original failure cannot be reproduced.
    changed = {"stderr_tail": "ValueError: different tariff"} if crash else {"outcome": {"passed": False, "observed": 19}}
    snapshot["candidate"] = {**original["candidate"], **changed}
    altered.write_text(json.dumps(archived))
    different_exit, different = verify(repaired, altered)
    calls = len(trace.read_text().splitlines())
    snapshot.update(original)
    snapshot["probe_sha256"] = "0" * 64
    altered.write_text(json.dumps(archived))
    digest_exit, _ = verify(repaired, altered)
    preserved = fixture.state() == initial and fixture.receipt.read_bytes() == receipt
    expected = [13, "crashed" if crash else 17]
    passed = (not gate.accepted and gate.validation_replay[1]["ok"]
              and good_exit == 0 and good == [*expected, 25] and bad_exit == 1 and bad == [*expected, 21]
              and (legacy_exit == 1 if crash else (legacy_exit, legacy) == (0, good))
              and different_exit == 1 and different == good and digest_exit == 1 and calls == (11 if crash else 14)
              and calls == len(trace.read_text().splitlines()) and preserved)
    return {"passed": passed, "observed": {"repaired": [good_exit, good], "ineffective": [bad_exit, bad],
            "legacy_exit": legacy_exit, "different_failure_exit": different_exit,
            "digest_mismatch_exit": digest_exit, "probe_calls": calls,
            "checkout_and_receipt_preserved": preserved}}


def test_archived_behavior_repair(tmp_path):
    for case in ("unmet", "crashed"):
        result = observe(tmp_path / case, crash=case == "crashed")
        assert result["passed"], result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-tariff-") as directory:
        cases = {case: observe(Path(directory) / case, crash=case == "crashed") for case in ("unmet", "crashed")}
        print(json.dumps({"passed": all(row["passed"] for row in cases.values()),
                          "observed": {case: row["observed"] for case, row in cases.items()}}))
