"""Replay the archived Cursor cleanup failure through an actual Git mission turn."""

import json
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path
from unittest.mock import patch

SESSION = "invoice-session"
DIAGNOSTIC = "owned process did not exit within cleanup grace"


def cursor_wire(work, mode):
    (work / "invoice.txt").write_text("42", encoding="ascii")
    result = {"status": "continue", "summary": "Invoice total 42"}
    print(json.dumps({"type": "result", "subtype": "success", "session_id": SESSION, "result": json.dumps(result)}),
          flush=True)
    if mode == "timeout":
        subprocess.run([sys.executable, "-c", "import time; time.sleep(60)"], check=True)


def observe(root, mode):
    from blackhole_agent import process_capture, unbound
    from blackhole_agent.kernels import cursor_cli

    root.mkdir()
    work = root / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
    (work / "invoice.txt").write_text("0", encoding="ascii")
    subprocess.run(["git", "add", "invoice.txt"], cwd=work, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgSign=false", "-c", "core.hooksPath=.no-hooks",
                    "commit", "-qm", "Start invoice"], cwd=work, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()
    state_path = root / "state.json"
    state = unbound.UnboundMission(1, root.name, "", "", str(root), str(work), "main", "main",
                                   base_head=head, last_milestone_head=head, kernel="cursor", timeout_seconds=3)
    if mode == "clean":
        state.stage, state.selection_checked = "execution", True
    unbound.save_mission(state_path, state)

    calls = []
    cleanup = process_capture._terminate_owned_tree

    def report_cleanup(process, job):
        # Reap the real fixture first. Only the recorded OS observation is fault-injected.
        return cleanup(process, job) or (DIAGNOSTIC if mode != "clean" else "")

    def dispatch(mission, prompt, output, **kwargs):
        calls.append(mission.kernel)
        if mission.kernel == "cursor":
            with patch.object(process_capture, "_terminate_owned_tree", report_cleanup):
                return unbound.invoke_kernel_turn(mission, prompt, output)
        (work / "invoice.txt").write_text("99", encoding="ascii")
        return unbound.KernelTurnResult("codex", '{"status":"continue","summary":"Replayed task"}', "replacement", (), "")

    tick = partial(unbound.run_unbound_turn, state_path, kernel_runner=dispatch, command_runner=partial(subprocess.run))
    execute = partial(unbound.execute_kernel_turn_with_salvage, installed_kernels={"cursor", "codex"}, probe_peers=False)
    with (
        patch.object(unbound, "execute_kernel_turn_with_salvage", execute),
        patch.object(cursor_cli, "resolve_cursor_binary", return_value=sys.executable),
        patch.object(cursor_cli, "build_cursor_command", return_value=[
            sys._base_executable, __file__, "cursor", str(work), mode,
        ]),
    ):
        if mode == "restart":
            with patch.object(unbound, "_persist_unbound_turn", side_effect=InterruptedError("controller interrupted")):
                try:
                    tick()
                except InterruptedError:
                    pass
        record = tick()
        saved = unbound.load_mission(state_path)
        if saved.status == "blocked":
            try:
                tick()
            except RuntimeError as error:
                refused = "Mission is blocked" in str(error)
            else:
                refused = False
        else:
            refused = False
    receipts = sorted(root.glob("turns/*/attempt-*/kernel/latest-cursor-run.json"))
    receipt = json.loads(receipts[0].read_bytes()) if len(receipts) == 1 else {}
    observed = {"dispatches": calls, "status": saved.status, "session": saved.session_id,
                "amount": (work / "invoice.txt").read_text(encoding="ascii"),
                "summary": record["summary"], "turn_status": record["effective_status"], "refused_again": refused,
                "returncode": receipt.get("returncode"), "final": receipt.get("decision_final"),
                "timeout": receipt.get("timed_out"),
                "recorded_receipt": len(receipts) == 1 and Path(record["kernel_result_path"]) == receipts[0],
                "cleanup_diagnostic": DIAGNOSTIC in receipt.get("stderr_tail", "")}
    return observed


def run(root):
    result = {mode: observe(root / mode, mode) for mode in ("fault", "timeout", "restart", "clean")}
    passed = all(
        row["dispatches"] == ["cursor"] and row["status"] == row["turn_status"] == "blocked"
        and row["session"] == SESSION and row["amount"] == "42" and row["final"] is False
        and row["refused_again"] and row["recorded_receipt"] and row["cleanup_diagnostic"]
        and row["timeout"] is (mode == "timeout")
        and (mode == "timeout" or row["returncode"] == 0)
        for mode, row in result.items() if mode != "clean"
    )
    clean = result["clean"]
    passed &= (clean["dispatches"] == ["cursor"] and clean["status"] == "active"
               and clean["summary"] == "Invoice total 42" and clean["final"] is True)
    return {"passed": passed, "observed": result}


if __name__ == "__main__":
    if sys.argv[1:2] == ["cursor"]:
        cursor_wire(Path(sys.argv[2]), sys.argv[3])
    else:
        with tempfile.TemporaryDirectory(prefix="provider-cleanup-") as directory:
            print(json.dumps(run(Path(directory))))
