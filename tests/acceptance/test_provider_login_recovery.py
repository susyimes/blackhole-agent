"""Replay the recorded Cursor refusal and observe task delivery across independent dispatchers."""

import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent.kernel_salvage import execute_kernel_turn_with_salvage
from blackhole_agent.unbound import KernelTurnResult, app, invoke_kernel_turn


SIGN_IN = "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY environment variable."
START = datetime(2026, 11, 28, tzinfo=timezone.utc)
AFTER_COOLDOWN = 7 * 24 * 60
REFUSED_MODEL = "retired-model"
REFUSALS = {
    "refuse": SIGN_IN,
    "unauthorized": "401 Unauthorized",
    "model_refusal": f"Cannot use this model: {REFUSED_MODEL}",
    "quota": "402 Payment Required: usage balance exhausted",
    "disconnected": "Client network socket disconnected before secure TLS connection was established",
}


def deliver(root, label, minute, *, requested="cursor", mode="serve", prepare=None):
    paused = mode.startswith("hold-")
    mode = mode.removeprefix("hold-")
    state = SimpleNamespace(kernel=requested, repo_path=str(root), workspace_path=str(root), goal=label,
                            session_id="", session_started=False, model=None, timeout_seconds=10,
                            return_kernel="", return_model=None)
    if mode == "model_refusal":
        state.model = REFUSED_MODEL
    if prepare is not None:
        state.return_kernel, state.return_model = "cursor", REFUSED_MODEL
        state.session_id, state.session_started = "saved-peer-session", True
    trace = []

    def transport(argv, *, input, **kwargs):
        trace.append("cursor")
        if paused:
            (root / (label + ".entered")).touch()
            deadline = time.monotonic() + 12
            while not (root / (label + ".release")).exists():
                if time.monotonic() >= deadline:
                    return subprocess.CompletedProcess(argv, 1, "", "fixture hold expired")
                time.sleep(0.02)
        if mode in REFUSALS:
            return subprocess.CompletedProcess(argv, 1, "", REFUSALS[mode])
        message = "incomplete reply" if mode == "malformed" else json.dumps({"status": "continue", "summary": input})
        result = {"type": "result", "subtype": "success", "session_id": "fixture", "result": message}
        return subprocess.CompletedProcess(argv, 0, json.dumps(result), "")

    def dispatch(state, prompt, attempt, **kwargs):
        if state.kernel == "cursor":
            return invoke_kernel_turn(state, prompt, attempt, command_runner=transport)
        trace.append(f"{state.kernel}:{state.session_id}" if prepare is not None else state.kernel)
        if mode == "peer_failed":
            raise RuntimeError("peer process unavailable")
        return KernelTurnResult(state.kernel, json.dumps({"status": "continue", "summary": prompt}), "peer", (), "")

    def local_tick(state, workspace):
        trace.append("local")
        return {"summary": state.goal}

    def ping(name):
        return {"ok": True, "evidence": f"{name} version 1.0"}

    _, decision, _ = execute_kernel_turn_with_salvage(
        state, label, root / label, kernel_runner=dispatch, installed_kernels={"cursor", "codex"},
        local_action=local_tick, peer_probe=ping, now=START + timedelta(minutes=minute), refresh_prompt=prepare,
    )
    return {"calls": trace, "delivered_by": state.kernel, "reply": decision.summary}


def fresh_delivery(root, label, minute, mode):
    result = subprocess.run([sys.executable, __file__, str(root), label, str(minute), mode],
                            capture_output=True, text=True, check=True, timeout=12)
    return json.loads(result.stdout)


@contextmanager
def holding(root, label, minute, mode="serve"):
    # The OS closes this dispatcher's handles on kill. The witness never deletes a lock.
    command = [sys.executable, __file__, str(root), label, str(minute), f"hold-{mode}"]
    env = os.environ.copy()
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # Own the interpreter holding the trial. A killed venv launcher can leave it running.
        env["__PYVENV_LAUNCHER__"] = sys.executable
        command[0] = sys._base_executable
    with subprocess.Popen(
        command, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        try:
            deadline = time.monotonic() + 12
            while not (root / (label + ".entered")).exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"{label} did not reach the provider")
                time.sleep(0.02)
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def release(root, label, process):
    (root / (label + ".release")).touch()
    stdout, stderr = process.communicate(timeout=8)
    if process.returncode:
        raise RuntimeError(stderr)
    return json.loads(stdout)


def login_command(root, minute, trip=None):
    args = ["retry-login", "cursor", "--repo-path", str(root)]
    if trip is not None:
        args += ["--trip", str(trip)]
    with patch("blackhole_agent.kernel_health._utc_now", side_effect=lambda now=None: now or START + timedelta(minutes=minute)):
        result = CliRunner().invoke(app, args)
    data = json.loads(result.stdout) if result.exit_code == 0 else {}
    return result.exit_code, data.get("state"), data.get("trip_count"), data.get("login_retry_required")


def observe(root):
    rows = {}

    def run(label, minute, **options):
        rows[label] = deliver(root, label, minute, **options)

    run("refused", 0, mode="unauthorized")
    rows["fresh_wake"] = fresh_delivery(root, "fresh_wake", 5, "refuse")
    run("background_ping", 61, requested="codex")
    with holding(root, "aborted_trial", 62):
        run("overlapping_request", 63)
        run("overlapping_failover", 63, requested="codex", mode="peer_failed")
    run("trial_after_crash", 64, mode="unauthorized")
    run("renewed_cooldown", 65, mode="refuse")
    run("malformed_trial", 190, mode="malformed")
    run("disconnected_trial", 191, mode="disconnected")
    run("after_transport_cooldown", 372, requested="codex")
    with holding(root, "successful_trial", 373) as owner:
        run("before_recovery", 374)
        rows["successful_trial"] = release(root, "successful_trial", owner)
    with holding(root, "healthy_overlap", 375) as healthy:
        run("after_recovery", 376)
        rows["healthy_overlap"] = release(root, "healthy_overlap", healthy)

    expected = {
        "refused": ["cursor", "codex"], "fresh_wake": ["codex"], "background_ping": ["codex"],
        "overlapping_request": ["codex"], "overlapping_failover": ["codex", "local"],
        "trial_after_crash": ["cursor", "codex"], "renewed_cooldown": ["codex"],
        "malformed_trial": ["cursor", "codex"], "disconnected_trial": ["cursor", "codex"],
        "after_transport_cooldown": ["codex"], "before_recovery": ["codex"],
        "successful_trial": ["cursor"], "after_recovery": ["cursor"], "healthy_overlap": ["cursor"],
    }
    passed = all(
        rows[label] == {"calls": calls, "delivered_by": calls[-1], "reply": label} for label, calls in expected.items()
    )
    return {"passed": passed, "observed": rows}


def early_login(root):
    root.mkdir()
    observed, expected = {}, {}

    def cli(label, minute, trip=None, *, expect=(0, "open", 1, True)):
        observed[label] = login_command(root, AFTER_COOLDOWN + minute, trip)
        expected[label] = expect
        return observed[label][0] == 0

    def task(label, minute, calls, *, run=deliver, mode="serve"):
        observed[label] = run(root, label, AFTER_COOLDOWN + minute, mode=mode)
        expected[label] = {"calls": calls, "delivered_by": calls[-1], "reply": label}

    task("initial_refusal", -AFTER_COOLDOWN, ["cursor", "codex"], mode="refuse")
    task("late_wake", 3, ["codex"], run=fresh_delivery, mode="refuse")
    cli("inspect", 4)
    task("inspect_is_read_only", 5, ["codex"])
    cli("authorize_trip_1", 6, 1, expect=(0, "half_open", 1, False))
    task("refuses_early", 7, ["cursor", "codex"], mode="refuse")
    cli("stale_trip", 8, 1, expect=(2, None, None, None))
    cli("new_trip_requires_login", 8, expect=(0, "open", 2, True))
    task("still_cooling", 9, ["codex"])
    if cli("authorize_trip_2", 10, 2, expect=(0, "half_open", 2, False)):
        with holding(root, "early_reply", AFTER_COOLDOWN + 11) as owner:
            cli("duplicate_request", 12, 2, expect=(2, None, None, None))
            task("concurrent_wake", 12, ["codex"])
            observed["early_reply"] = release(root, "early_reply", owner)
    else:
        observed["early_reply"] = deliver(root, "early_reply", AFTER_COOLDOWN + 11)
    expected["early_reply"] = {"calls": ["cursor"], "delivered_by": "cursor", "reply": "early_reply"}
    task("served_after_login", 13, ["cursor"], run=fresh_delivery)
    task("quota_refusal", 14, ["cursor", "codex"], mode="quota")
    cli("cannot_release_quota", 15, 3, expect=(2, None, None, None))
    task("quota_remains_open", 16, ["codex"])
    return {"passed": observed == expected, "observed": observed}


def overlapping_refusals(root):
    observed = {}
    for mode, sibling_provider in (("refuse", "codex"), ("model_refusal", "cursor")):
        directory = root / mode
        directory.mkdir(parents=True)
        rows = observed[mode] = {}

        def prepare():
            if "refusal" not in rows:
                rows["refusal"] = fresh_delivery(directory, "refusal", 5, mode)
            return "invoice total 42"

        rows["waiting_task"] = deliver(directory, "pending invoices", 5, requested="codex", prepare=prepare)
        rows["sibling"] = deliver(directory, "sibling request", 6)
        rows["expected_sibling"] = sibling_provider

    passed = all(
        rows["refusal"] == {"calls": ["cursor", "codex"], "delivered_by": "codex", "reply": "refusal"}
        and rows["waiting_task"] == {
            "calls": ["codex:saved-peer-session"], "delivered_by": "codex", "reply": "invoice total 42",
        }
        and rows["sibling"] == {
            "calls": [rows["expected_sibling"]], "delivered_by": rows["expected_sibling"], "reply": "sibling request",
        }
        for rows in observed.values()
    )
    return {"passed": passed, "observed": observed}


def competing_provider_refusals(root):
    observed, expected = {}, {}
    for case, first, second, trip in (
        ("transport_first", "disconnected", "refuse", 2),
        ("sign_in_first", "refuse", "disconnected", 1),
        ("serving_trial_already_succeeded", "disconnected", "refuse", None),
    ):
        directory = root / case
        directory.mkdir(parents=True)
        rows = observed[case] = {}
        wanted = expected[case] = {"first": ["cursor", "codex"], "second": ["cursor", "codex"]}
        with holding(directory, "second", 2, second) as pending:
            rows["first"] = deliver(directory, "first", 1, mode=first)["calls"]
            if trip is None:
                rows["trial"] = deliver(directory, "timed_trial", AFTER_COOLDOWN)["calls"]
                wanted["trial"] = ["cursor"]
            rows["second"] = release(directory, "second", pending)["calls"]

        rows["post_cooldown"] = fresh_delivery(directory, "post_cooldown", AFTER_COOLDOWN + 1, "serve")["calls"]
        wanted["post_cooldown"] = ["cursor"] if trip is None else ["codex"]
        if trip is not None:
            rows["hold"] = login_command(directory, AFTER_COOLDOWN + 2)
            wanted["hold"] = (0, "open", trip, True)
            if trip == 2:
                rows["stale_approval"] = login_command(directory, AFTER_COOLDOWN + 3, 1)[0]
                wanted["stale_approval"] = 2
            rows["approved"] = login_command(directory, AFTER_COOLDOWN + 4, trip)
            wanted["approved"] = (0, "half_open", trip, False)
            rows["resumed"] = fresh_delivery(directory, "resumed", AFTER_COOLDOWN + 5, "serve")["calls"]
            wanted["resumed"] = ["cursor"]
    return {"passed": observed == expected, "observed": observed}


if __name__ == "__main__":
    # The real Cursor adapter uses the deterministic wire transcript above for its process I/O.
    os.environ["CURSOR_AGENT_BIN"] = sys.executable
    if len(sys.argv) == 5:
        print(json.dumps(deliver(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), mode=sys.argv[4])))
    else:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = {"automatic": observe(root), "manual": early_login(root / "early"),
                       "overlap": overlapping_refusals(root / "overlap"),
                       "competing": competing_provider_refusals(root / "competing")}
        print(json.dumps({"passed": all(report["passed"] for report in reports.values()),
                          "observed": {name: report["observed"] for name, report in reports.items()}}))
