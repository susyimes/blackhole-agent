# replay-input: tests/acceptance/test_webhook_replay_guard.py
"""Recover a real webhook delivery at each checkpoint before tool dispatch."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from http.client import RemoteDisconnected
from pathlib import Path
from queue import Queue
from threading import Barrier, Thread

from blackhole_agent import invocation_webhooks as webhooks

FIXTURE = Path(webhooks.__file__).resolve().parents[2] / "tests/acceptance/test_webhook_replay_guard.py"
INTAKE_EXIT = 73
INTAKE_LABEL = "lost-at-intake"


def serve_variant(root, mode, fixture):
    from blackhole_agent.capability_service import serve

    save = webhooks.atomic_write_json

    def interrupt_checkpoint(path, record, **kwargs):
        if mode == "intake" and path.parent.name == "webhook-runs" and record.get("status") == "accepted":
            os._exit(INTAKE_EXIT)
        if mode == "dispatch" and record.get("status") == "running":
            (root / "before-dispatch").touch()
            time.sleep(30)
        save(path, record, **kwargs)

    webhooks.atomic_write_json = interrupt_checkpoint
    capability = "capability.absorbed-other" if mode == "mismatch" else fixture["CAPABILITY"]
    serve(root, token=fixture["TOKEN"], webhook_secret=fixture["SECRET"], webhook_hook=["issue=" + capability])


def start_variant(root, stack, mode):
    source = Path(webhooks.__file__).resolve().parents[1]
    process = stack.enter_context(subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(root), mode],
        env={**os.environ, "PYTHONPATH": str(source)}, stdout=subprocess.PIPE, text=True,
    ))
    stack.callback(process.kill)
    ready = Queue()
    Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
    return json.loads(ready.get(timeout=15))["listening"], process


def observe(root, stack, fixture):
    fixture["install_tool"](root)
    request, until, server = (fixture[name] for name in ("request", "until", "server"))
    artifacts = root / ".blackhole-agent/invocation-artifacts"

    def effects(label, *, wait=0):
        return until(lambda: list(artifacts.glob("*/" + label)), bool, seconds=wait)

    def finish(port, run_id):
        return until(lambda: request(port, "/hooks/" + run_id)[1],
                     lambda row: row.get("status") not in {"accepted", "running"})

    owner, process = start_variant(root, stack, "dispatch")
    status, accepted = request(owner, "/hooks/issue", "queued")
    run_id = accepted["run_id"]
    paused = until((root / "before-dispatch").exists, bool)
    count_before = len(effects("queued"))
    peer, survivor = stack.enter_context(server(root))
    process.kill()
    process.wait(timeout=5)
    # Look for the tool effect before polling the receipt or retrying the delivery.
    ran_in_background = bool(effects("queued", wait=4))
    result = finish(peer, run_id)
    retry_status, retry = request(peer, "/hooks/issue", "queued")
    queued = [status, paused, count_before, ran_in_background, result.get("status"),
              (result.get("output") or {}).get("issued"), retry_status, retry.get("run_id") == result.get("run_id") == run_id]

    status, accepted = request(peer, "/hooks/issue", "lost-worker")
    run_id = accepted["run_id"]
    marks = effects("lost-worker", wait=5)
    _, running = request(peer, "/hooks/" + run_id)
    survivor.kill()
    survivor.wait(timeout=5)
    for mark in marks:
        (mark.parent / "release").touch()
    restarted, replica = stack.enter_context(server(root))
    uncertain = [status, bool(marks), running.get("status"), finish(restarted, run_id).get("status")]
    uncertain_retry, retry = request(restarted, "/hooks/issue", "lost-worker")

    owner, crashed = start_variant(root, stack, "intake")
    with suppress(RemoteDisconnected, ConnectionResetError):
        request(owner, "/hooks/issue", INTAKE_LABEL)
    exit_code = crashed.wait(timeout=5)
    index = json.loads((root / webhooks.DELIVERIES_RELATIVE).read_bytes())
    reserved = index["receipts"][index["fingerprints"][-1]]["run_id"]
    effects_before_retry = len(effects(INTAKE_LABEL))
    other, _ = start_variant(root, stack, "mismatch")
    mismatch = request(other, "/hooks/issue", INTAKE_LABEL)
    peer, second_replica = stack.enter_context(server(root))
    barrier = Barrier(2)

    def redeliver(port):
        barrier.wait(timeout=5)
        return request(port, "/hooks/issue", INTAKE_LABEL)

    with ThreadPoolExecutor(max_workers=2) as clients:
        redeliveries = list(clients.map(redeliver, (restarted, peer)))
    recovered = finish(restarted, reserved)
    for worker in (replica, second_replica):
        worker.kill()
        worker.wait(timeout=5)
    replacement, _ = stack.enter_context(server(root))
    persisted = request(replacement, "/hooks/" + reserved)[1]
    uncertain.append(request(replacement, "/hooks/" + run_id)[1].get("status"))
    issued = effects(INTAKE_LABEL)
    counts = [len(effects(label)) for label in ("queued", "lost-worker", INTAKE_LABEL)]
    duplicate = (409, {"ok": False, "error": "webhook_replayed", "run_id": reserved})
    intake_ok = (
        exit_code == INTAKE_EXIT and effects_before_retry == 0
        and mismatch == (409, {"ok": False, "error": "webhook_replayed"}) and redeliveries == [duplicate, duplicate]
        and persisted == recovered and recovered.get("status") == "completed" and recovered.get("run_id") == reserved
        and len(issued) == 1 and recovered.get("invocation_id") == issued[0].parent.name
        and recovered.get("output") == {"issued": INTAKE_LABEL, "receipt": issued[0].read_text(encoding="ascii")}
        and recovered.get("artifacts") == [{"name": INTAKE_LABEL, "bytes": issued[0].stat().st_size}]
    )
    passed = (queued == [202, True, 0, True, "completed", "queued", 409, True]
              and uncertain == [202, True, "running", "interrupted", "interrupted"] and counts == [1, 1, 1]
              and uncertain_retry == 409 and retry.get("run_id") == run_id and intake_ok)
    return {"passed": passed, "observed": {
        "queued": queued, "already_started": [*uncertain, uncertain_retry, retry.get("run_id") == run_id],
        "intake_exit": exit_code, "effects_before_retry": effects_before_retry, "mismatch": mismatch,
        "reserved": reserved, "redeliveries": redeliveries, "recovered": recovered,
        "survives_restart": persisted == recovered, "effects_after_restart": counts,
    }}


if __name__ == "__main__":
    fixture = runpy.run_path(str(FIXTURE))
    if len(sys.argv) == 3:
        serve_variant(Path(sys.argv[1]), sys.argv[2], fixture)
    else:
        with tempfile.TemporaryDirectory(prefix="hook-dispatch-") as directory, ExitStack() as stack:
            print(json.dumps(observe(Path(directory), stack, fixture)))
