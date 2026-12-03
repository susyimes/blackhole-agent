# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Recover an invoice failure that requires state from separate validator processes."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from blackhole_agent import validation_replay


def observe(root):
    helper = Path(validation_replay.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"](root)
    module = "tests/test_invoices.py"
    victim = module + "::test_invoice"
    fixture.write(module, """
import json, os
from pathlib import Path
from pricing import RATE

def test_reserve():
    (Path(os.environ["BLACKHOLE_DURABLE_ROOT"]) / "order").write_text(str(os.getpid()))

def test_noise():
    pass

def test_quote():
    order = Path(os.environ["BLACKHOLE_DURABLE_ROOT"]) / "order"
    if order.exists() and int(order.read_text()) != os.getpid():
        Path("invoice.json").write_text(json.dumps([os.getpid(), RATE]))

def test_invoice():
    if Path("invoice.json").exists():
        writer, price = json.loads(Path("invoice.json").read_text())
        if writer != os.getpid() and price != 7:
            raise ValueError(f"quoted price {price} differs from the agreed price 7")
""")
    pricing = fixture.write("pricing.py", "RATE = 7\n")
    baseline = fixture.commit("agreed price")
    fixture.write("pricing.py", "RATE = 9\n")
    fixture.git("add", "pricing.py")
    tree = fixture.git("write-tree")
    commands = [f"python -m pytest -q {module}::test_{name}" for name in ("reserve", "noise", "quote", "invoice")]
    path = os.pathsep.join((str(Path(sys.executable).parent), fixture.env["PATH"]))
    with patch.dict(os.environ, {**fixture.env, "PATH": path}):
        checks = validation_replay.reproduce_resilient(
            fixture.repo, [dict(command=command, exit_code=0) for command in commands], timeout=15, turn_dir=root)
    exits = [row["reproduced_exit_code"] for row in checks]
    failure = next((p for p in checks[-1].get("pytest_failures", []) if p["nodeid"] == victim), {})
    snapshot = dict(command="controller:behavior-acceptance", baseline_commit=baseline, candidate_tree=tree)
    live_invoice = fixture.write("invoice.json", "operator's pending invoice")
    dirty = fixture.dirty(pricing)

    def diagnose(rows):
        receipt = json.dumps(dict(milestone_gate=dict(requested=True, accepted=False,
                                                      validation_replay=[snapshot, *rows]))).encode()
        fixture.receipt.write_bytes(receipt)
        code, report = fixture.diagnose("--isolate-pytest-order", victim, timeout=35)
        return code, report.get("test_order_isolation", {}), fixture.receipt.read_bytes() == receipt

    code, isolation, intact = diagnose(checks)
    witness = isolation.get("commands", [])
    trials = {tuple(row["positions"]): row for row in isolation.get("trials", []) if "positions" in row}
    required = [commands[i] for i in (0, 2, 3)]
    controls = [trials.get(positions, {}).get("status") for positions in ((4,), (1, 4), (3, 4))]
    reproduced = trials.get((1, 3, 4), {})
    mismatched = {**checks[-1], "pytest_failures": [{**failure, "message": "a different invoice failed"}]}
    bad_code, wrong_failure, wrong_intact = diagnose([*checks[:-1], mismatched])
    unsupported = {**checks[1], "command": "git status --short"}
    unknown_code, unknown, unknown_intact = diagnose([checks[0], unsupported, *checks[2:]])
    preserved = (intact and wrong_intact and unknown_intact and fixture.state() == dirty
                 and live_invoice.read_text() == "operator's pending invoice")
    external = []
    if witness == required:
        # Execute the returned commands with plain pytest, then reverse just the two prerequisites.
        for sequence in (witness, [witness[1], witness[0], witness[2]]):
            with tempfile.TemporaryDirectory(dir=root) as directory:
                checkout = Path(directory)
                state = checkout / "state"
                state.mkdir()
                for name in (module, "pricing.py"):
                    file = checkout / name
                    file.parent.mkdir(exist_ok=True)
                    file.write_text(fixture.git("show", tree + ":" + name), encoding="utf-8")
                env = {**fixture.env, "BLACKHOLE_DURABLE_ROOT": str(state)}
                external.append([subprocess.run([sys.executable, *command.split()[1:]], cwd=checkout, env=env,
                                                capture_output=True, timeout=15).returncode for command in sequence])
    observed = dict(original_exits=exits, original_failure=failure.get("message"), replay_exit=code,
                    status=isolation.get("status"), commands=witness, phase=reproduced.get("phase"),
                    replayed_failure=reproduced.get("message"), passing_controls=controls, checkout_preserved=preserved,
                    independent_exits=external,
                    mismatched=[bad_code, wrong_failure.get("status")], unsupported=[unknown_code, unknown.get("status")])
    passed = (exits == [0, 0, 0, 1] and code == 0 and isolation.get("status") == "cross_command"
              and witness == required and controls == ["passed"] * 3 and reproduced.get("status") == "failed"
              and reproduced.get("nodeid") == victim and reproduced.get("phase") == failure.get("phase") == "call"
              and reproduced.get("message") == failure.get("message") == "ValueError: quoted price 9 differs from the agreed price 7"
              and external == [[0, 0, 1], [0, 0, 0]] and preserved and bad_code == unknown_code == 1
              and all(item.get("status") == "inconclusive" and not item.get("commands") for item in (wrong_failure, unknown)))
    return {"passed": passed, "observed": observed}


def test_validation_command_order(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-command-order-") as directory:
        print(json.dumps(observe(Path(directory))))
