# replay-input: tests/acceptance/test_webhook_replay_guard.py
"""Fill a webhook queue over HTTP, replace its accepting server, and count real tool effects."""

import hmac
import json
import os
import runpy
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from threading import Thread

import blackhole_agent


def replica(root, stack):
    env = dict(os.environ, PYTHONPATH=str(Path(blackhole_agent.__file__).resolve().parents[1]))
    process = stack.enter_context(subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(root)], env=env, stdout=subprocess.PIPE, text=True,
    ))
    stack.callback(process.kill)
    ready = Queue()
    Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
    return json.loads(ready.get(timeout=15))["listening"], process


def probe(root, stack, fixture):
    fixture["install_tool"](root)
    until = fixture["until"]
    artifacts = root / ".blackhole-agent" / "invocation-artifacts"
    holder, waiting, overflow = "lost-response", "waiting", "overflow"

    def effects(label):
        return list(artifacts.glob("*/" + label))

    def post(port, label):
        body = json.dumps({"input": {"label": label}}).encode()
        signature = hmac.digest(fixture["SECRET"].encode(), body, "sha256").hex()
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=" + signature}
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("POST", "/hooks/issue", body, headers)
            with client.getresponse() as response:
                return response.status, json.load(response), response.getheader("Retry-After")

    def run(port, run_id):
        return fixture["request"](port, "/hooks/" + run_id)[1]

    def finish(port, run_id, label):
        record = until(lambda: run(port, run_id), lambda row: row.get("status") not in {"accepted", "running"})
        marks = effects(label)
        output = record.get("output") or {}
        return (record.get("run_id") == run_id and record.get("status") == "completed"
                and len(marks) == 1 and output.get("issued") == label
                and output.get("receipt") == marks[0].read_text(encoding="ascii"))

    survivor, _ = replica(root, stack)
    first_status, first, _ = post(survivor, holder)
    marks = until(lambda: effects(holder), bool)
    if len(marks) != 1:
        return {"passed": False, "observed": {"first_http": first_status, "holding_effects": len(marks)}}
    release = marks[0].parent / "release"
    stack.callback(release.touch)
    owner, process = replica(root, stack)
    second_status, second, _ = post(owner, waiting)
    if not first.get("run_id") or not second.get("run_id"):
        return {"passed": False, "observed": {"admitted_http": [first_status, second_status], "second": second}}
    first_id, second_id = first["run_id"], second["run_id"]
    # Give a worker time to encounter the occupied slot before replacing the accepting process.
    queued = until(lambda: run(owner, second_id), lambda row: row.get("status") != "accepted", seconds=0.7)
    code, refused, retry_after = post(owner, overflow)
    repeats = [post(survivor, holder), post(survivor, waiting)]
    same_ids = [body.get("run_id") == ident for (_, body, _), ident in zip(repeats, (first_id, second_id))]
    observed = {
        "admitted_http": [first_status, second_status],
        "while_busy": [run(survivor, first_id).get("status"), queued.get("status")],
        "queue_error": queued.get("error"),
        "overflow_http": code, "overflow_error": refused.get("error"), "retry_after": retry_after,
        "duplicate_http": [status for status, _, _ in repeats], "original_ids": same_ids,
        "effects_before_release": [len(effects(label)) for label in (holder, waiting, overflow)],
    }
    passed = (observed["admitted_http"] == [202, 202] and observed["while_busy"] == ["running", "accepted"]
              and code == 429 and refused.get("error") == "webhook_queue_full" and "run_id" not in refused
              and (retry_after or "").isdigit() and int(retry_after) > 0
              and observed["duplicate_http"] == [409, 409] and all(same_ids)
              and observed["effects_before_release"] == [1, 0, 0])
    process.kill()
    process.wait(timeout=5)
    replacement, _ = replica(root, stack)
    observed["after_restart"] = run(replacement, second_id).get("status")
    release.touch()
    observed["background_effect"] = bool(until(lambda: effects(waiting), bool, seconds=4))
    delivered = [finish(replacement, first_id, holder), finish(survivor, second_id, waiting)]
    retried, third, _ = post(replacement, overflow)
    observed["retry_http"] = retried
    delivered.append(retried == 202 and finish(survivor, third["run_id"], overflow))
    observed["outputs_match_artifacts"] = delivered
    observed["final_effect_counts"] = [len(effects(label)) for label in (holder, waiting, overflow)]
    passed = (passed and observed["after_restart"] == "accepted" and observed["background_effect"]
              and all(delivered) and observed["final_effect_counts"] == [1, 1, 1])
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    source = Path(blackhole_agent.__file__).resolve().parents[2]
    fixture = runpy.run_path(str(source / "tests/acceptance/test_webhook_replay_guard.py"))
    if len(sys.argv) == 2:
        from blackhole_agent import invocation_webhooks
        from blackhole_agent.capability_service import serve

        # Apply the identical window to releases that predate the environment setting.
        invocation_webhooks.MAX_DELIVERIES = int(os.environ["BLACKHOLE_WEBHOOK_DELIVERY_LIMIT"])
        sys.exit(serve(Path(sys.argv[1]), token=fixture["TOKEN"], webhook_secret=fixture["SECRET"],
                       webhook_hook=["issue=" + fixture["CAPABILITY"]]))
    os.environ.update(BLACKHOLE_MAX_INFLIGHT="1", BLACKHOLE_WEBHOOK_DELIVERY_LIMIT="2")
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        result = probe(Path(directory), stack, fixture)
    print(json.dumps(result))
