# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Replay a rejected invoice change in an independent clone after the author checkout is gone."""

import json
import os
import random
import sys
import tempfile
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from blackhole_agent import unbound


def observe(root):
    helper = Path(unbound.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"]
    reader, bundle = root / "review clone", root / "invoice.bundle"
    with tempfile.TemporaryDirectory(dir=root) as author:
        work = fixture(Path(author))
        probe = "tests/acceptance/quote.py"
        work.write(".gitignore", probe + "\n")
        work.write("src/invoice.py", "TOTAL = 10\n")
        work.write("tests/test_invoice.py", "from src.invoice import TOTAL\ndef test_bill(): assert TOTAL in (10, 15)\n")
        work.write(probe, "import json\nfrom invoice import TOTAL\nprint(json.dumps(dict(passed=TOTAL == 15, observed=TOTAL)))\n")
        bulk = work.repo / "baseline.bin"
        bulk.write_bytes(random.Random(73).randbytes(256 * 1024))
        baseline = work.commit("published tariff")
        work.git("clone", "--no-local", "--", str(work.repo), str(reader))
        work.write("src/invoice.py", "TOTAL = 12\n")
        work.git("add", "src/invoice.py")
        tree = work.git("write-tree")
        decision = unbound.TurnDecision.from_payload(dict(
            status="milestone", acceptance_probe=probe, capability_delta="Quote the revised invoice total.",
            outcome_evidence=["Customer invoice"], validation=[{"command": "python -m pytest -q tests/test_invoice.py", "exit_code": 0}],
        ))
        path = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))
        with patch.dict(os.environ, {**work.env, "PATH": path}):
            gate = unbound.evaluate_milestone(decision, workspace=work.repo, autonomous=True, baseline_ref=baseline,
                                              candidate_tree=tree, changed_paths=["src/invoice.py"], turn_dir=Path(author))
        work.receipt = root / "turn.json"
        work.receipt.write_text(json.dumps({"milestone_gate": gate.to_dict()}), encoding="utf-8")
        raw = work.receipt.read_bytes()
        original = work.dirty(work.repo / "src/invoice.py")
        export, _ = work.diagnose("--export-replay-bundle", str(bundle))
        source_intact = original == work.state() and work.receipt.read_bytes() == raw

    work.repo = reader
    work.git("remote", "remove", "origin")
    work.git("checkout", "--orphan", "repair")
    work.write("src/invoice.py", "TOTAL = 15\n")
    repair = work.commit("bill the agreed amount")
    notes = work.write("review.txt", "private review\n")
    state = work.dirty(reader / "src/invoice.py")
    index = reader / ".git/index"
    index_before = index.read_bytes()
    missing, _ = work.diagnose("--verify-behavior-repair", repair)
    work.receipt = bundle
    good, verified = work.diagnose("--verify-behavior-repair", repair)
    bad, refused = work.diagnose("--verify-behavior-repair", baseline)
    diagnostic, report = work.diagnose()
    quotes = [verified.get(side, {}).get("outcome", {}).get("observed") for side in ("baseline", "rejected", "repair")]
    bills = [(case["outcome"], case["candidate"].get("nodeid")) for case in report.get("cases", [])]
    work.receipt = root / "broken.bundle"
    if bundle.exists():
        work.receipt.write_bytes(bundle.read_bytes()[:-17])
    damaged, _ = work.diagnose("--verify-behavior-repair", repair)
    without_base = fixture(root / "unrelated")
    without_base.write("note", "unrelated history")
    without_base.commit("another project")
    without_base.receipt = bundle
    unavailable, _ = without_base.diagnose()
    isolated = (work.state() == state and index.read_bytes() == index_before and notes.read_text() == "private review\n"
                and work.run("git", "cat-file", "-e", tree).returncode != 0)
    size = bundle.stat().st_size if bundle.exists() else 0
    observed = dict(export_exit=export, bundle_bytes=size, receipt_only_exit=missing, repair_exit=good,
                    quotes=quotes, ineffective_exit=bad, pytest=bills, damaged_exit=damaged,
                    missing_baseline_exit=unavailable, source_preserved=source_intact, reviewer_preserved=isolated)
    if bundle.exists() and (good or diagnostic):
        observed.update(repair_error=verified.get("error"), diagnostic_error=report.get("error"))
    passed = (not gate.accepted and export == good == diagnostic == 0 and missing == bad == damaged == unavailable == 1
              and quotes == [10, 12, 15] and refused.get("repair", {}).get("outcome", {}).get("observed") == 10
              and bills == [("introduced", "tests/test_invoice.py::test_bill")] and 0 < size < 256 * 1024
              and source_intact and isolated)
    return {"passed": passed, "observed": observed}


def test_portable_rejection(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-review-") as directory:
        print(json.dumps(observe(Path(directory))))
