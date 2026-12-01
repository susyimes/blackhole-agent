# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Finish the unstarted checks of a rejected batch after replacing its checkout."""

import json
import os
import sys
import tempfile
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from blackhole_agent import validation_replay
from blackhole_agent.unbound import TurnDecision, evaluate_milestone


def observe(root):
    helper = Path(validation_replay.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"](root)
    trace = root / "calls"
    price = fixture.write("src/price.py", "RATE = 7\n")
    fixture.write("tests/acceptance/quote.py",
                  "import json\nfrom price import RATE\nprint(json.dumps({'passed': RATE == 9, 'observed': RATE}))\n")
    fixture.write("tests/test_quote.py", f"""
from pathlib import Path
from src.price import RATE
def record(value):
    with Path({str(trace)!r}).open('a') as log:
        print(value, file=log)
def test_completed():
    record('completed')
def test_quote():
    record(RATE)
    assert RATE == 9
def test_excluded():
    record('excluded')
""")
    lint_path = "invoice items/receipt.py"
    fixture.write(lint_path, "import os\n")
    baseline = fixture.commit("publish price 7")
    price.write_text("RATE = 9\n", encoding="ascii")
    fixture.write(lint_path, "import os\nprint(missing_price)\n")
    fixture.git("add", "-A")
    tree = fixture.git("write-tree")
    commands = ["python -m pytest -q tests/test_quote.py::test_completed",
                f'.venv/Scripts/python.exe -m ruff check --select F821 "{lint_path}"',
                "python -m pytest tests/test_quote.py::test_excluded && echo done",
                'uv run pytest -q tests/test_quote.py -k "not completed and not excluded"']
    decision = TurnDecision.from_payload(dict(status="milestone", acceptance_probe="tests/acceptance/quote.py",
        capability_delta="Quote the new price.", outcome_evidence=["A quote of 9"],
        validation=[{"command": command, "exit_code": 0} for command in commands]))
    clock = validation_replay.replay_clock
    path = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))
    with patch.dict(os.environ, {**fixture.env, "PATH": path}), patch.object(
        validation_replay, "replay_clock", lambda: clock() + (3600 if trace.exists() else 0),
    ):
        gate = evaluate_milestone(decision, changed_paths=["src/price.py"], workspace=fixture.repo,
                                  autonomous=True, baseline_ref=baseline, candidate_tree=tree, turn_dir=root)
    receipt = json.dumps({"milestone_gate": gate.to_dict()}).encode()
    fixture.receipt.write_bytes(receipt)
    old_branch = fixture.git("branch", "--show-current")
    fixture.git("checkout", "--orphan", "replacement")
    price.write_text("RATE = 100\n", encoding="ascii")
    fixture.write(lint_path, "print(100)\n")
    fixture.commit("replace catalog")
    fixture.git("branch", "-D", old_branch)
    fixture.git("reflog", "expire", "--expire=now", "--all")
    fixture.git("gc", "--prune=now")
    initial = fixture.dirty(price)
    code, report = fixture.diagnose("--run-deferred")
    rows = report.get("checks", [])
    exits = [(row["status"], row.get("exit_code")) for row in rows]
    diagnostic = rows[0].get("stdout_tail", "") if rows else ""
    original = [row.get("reproduced_exit_code") for row in gate.validation_replay[1:]]
    calls = trace.read_text().splitlines() if trace.exists() else []
    preserved = fixture.state() == initial and fixture.receipt.read_bytes() == receipt
    passed = (not gate.accepted and original == [0, None, None, None] and code == 1
              and report.get("candidate_tree") == tree and [row["command"] for row in rows] == commands[1:]
              and exits == [("failed", 1), ("unsupported", None), ("passed", 0)]
              and "F821" in diagnostic and "missing_price" in diagnostic and "F401" not in diagnostic
              and calls == ["completed", "9"] and preserved)
    return {"passed": passed, "observed": {"original_exits": original, "recovery_exit": code, "checks": exits,
            "ruff": diagnostic, "executed": calls, "checkout_and_receipt_preserved": preserved}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-deferred-") as directory:
        print(json.dumps(observe(Path(directory))))
