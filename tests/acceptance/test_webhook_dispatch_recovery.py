# replay-input: tests/acceptance/test_webhook_replay_guard.py
"""Kill a real webhook server immediately before and immediately after dispatch."""

import json
import runpy
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from queue import Queue
from threading import Thread

from blackhole_agent import invocation_webhooks as webhooks

FIXTURE = Path(webhooks.__file__).resolve().parents[2] / "tests/acceptance/test_webhook_replay_guard.py"


def pause_owner(root, fixture):
    from blackhole_agent.capability_service import serve

    save = webhooks.atomic_write_json

    def pause_before_running(path, record, **kwargs):
        if record.get("status") == "running":
            (root / "before-dispatch").touch()
            time.sleep(30)
        save(path, record, **kwargs)

    webhooks.atomic_write_json = pause_before_running
    serve(root, token=fixture["TOKEN"], webhook_secret=fixture["SECRET"], webhook_hook=["issue=" + fixture["CAPABILITY"]])


def observe(root, stack, fixture):
    fixture["install_tool"](root)
    request, until, server = (fixture[name] for name in ("request", "until", "server"))
    artifacts = root / ".blackhole-agent/invocation-artifacts"

    def effects(label, *, wait=0):
        return until(lambda: list(artifacts.glob("*/" + label)), bool, seconds=wait)

    def finish(port, run_id):
        return until(lambda: request(port, "/hooks/" + run_id)[1],
                     lambda row: row.get("status") not in {"accepted", "running"})

    process = stack.enter_context(subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(root)], stdout=subprocess.PIPE, text=True,
    ))
    stack.callback(process.kill)
    ready = Queue()
    Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
    owner = json.loads(ready.get(timeout=10))["listening"]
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
    restarted, _ = stack.enter_context(server(root))
    uncertain = [status, bool(marks), running.get("status"), finish(restarted, run_id).get("status")]
    time.sleep(0.65)  # Allow a discovery interval after starting the replacement.
    counts = [len(effects(label)) for label in ("queued", "lost-worker")]
    passed = (queued == [202, True, 0, True, "completed", "queued", 409, True]
              and uncertain == [202, True, "running", "interrupted"] and counts == [1, 1])
    return {"passed": passed, "observed": {"queued": queued, "already_started": uncertain, "effects_after_restart": counts}}


if __name__ == "__main__":
    fixture = runpy.run_path(str(FIXTURE))
    if len(sys.argv) > 1:
        pause_owner(Path(sys.argv[1]), fixture)
    else:
        with tempfile.TemporaryDirectory(prefix="hook-dispatch-") as directory, ExitStack() as stack:
            print(json.dumps(observe(Path(directory), stack, fixture)))
