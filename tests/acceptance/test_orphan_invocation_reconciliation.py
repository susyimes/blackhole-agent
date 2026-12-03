# replay-input: tests/acceptance/test_durable_invocation.py
"""Recover two interrupted HTTP calls from their external transaction records."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from blackhole_agent import capability_service


TOOL = """import json, os, sys, time, uuid
from pathlib import Path
data = json.load(sys.stdin)
label, gates = data["label"], Path(data["gate"])
store = Path(os.environ["BLACKHOLE_EFFECT_DIR"])
retry = (gates / "retry").exists()
applied = label == "posted" or retry
token = uuid.uuid4().hex
if applied:
    with (store / "appends.jsonl").open("a") as stream:
        print(json.dumps({"label": label, "transaction": token}), file=stream)
        stream.flush()
        os.fsync(stream.fileno())
record = {"transaction": token, "applied": applied, "status_code": 502,
          "response": {"ok": False, "error": "delivery failed after posting", "transaction": token}}
pending = store / "preparing"
pending.write_text(json.dumps(record))
pending.replace(store / (label + ".receipt"))
release = gates / ("finish" if retry else "retire")
deadline = time.monotonic() + 25
while not release.exists() and time.monotonic() < deadline:
    time.sleep(.02)
print(json.dumps({"saved": label, "token": token}))
"""


def observe(root):
    src = Path(capability_service.__file__).resolve().parents[1]
    fixture = runpy.run_path(str(src.parent / "tests/acceptance/test_durable_invocation.py"))
    fixture["fixture"](root)
    gates = root / "capabilities/absorbed/append-event"
    (gates / "tool.py").write_text(TOOL, encoding="utf-8")
    artifacts = root / ".blackhole-agent/invocation-artifacts"
    request, wait = fixture["request"], fixture["wait_for"]
    keys = ("posted", "voided")

    def invoke(server, key, label=None):
        body = {"capability_id": "capability.absorbed-append-event",
                "input": {"label": label or key, "mode": "post", "gate": str(gates)}}
        return request(server.base, "POST", "/invoke", body, key)

    def lookup(server, key):
        return request(server.base, "GET", "/invocations/" + key)[1]

    def resolve(key, decision):
        path = root / (uuid4().hex + ".json")
        path.write_text(json.dumps(decision), encoding="utf-8")
        run = subprocess.run(
            [sys.executable, "-m", "blackhole_agent.capability_service", "reconcile-invocation",
             "--root", str(root), key, str(path)], env={**os.environ, "PYTHONPATH": str(src)},
            capture_output=True, text=True, timeout=15,
        )
        if run.returncode == 2 and "invalid choice" in run.stderr and "reconcile-invocation" in run.stderr:
            return "command unavailable"
        reply = json.loads(run.stdout)
        return "accepted" if run.returncode == 0 and reply.get("ok") is True else reply.get("code")

    with ExitStack() as stack:
        def server():
            instance = fixture["Server"](src, root)
            stack.callback(instance.stop)
            return instance

        owner, peer = server(), server()
        clients = stack.enter_context(ThreadPoolExecutor(3))
        stack.callback((gates / "finish").touch)
        stack.callback((gates / "retire").touch)
        calls = [clients.submit(invoke, owner, key) for key in keys]
        if not wait(lambda: all(any(artifacts.glob(f"*/{key}.receipt")) for key in keys), seconds=10):
            raise RuntimeError("external system did not record both transactions")
        decisions = {}
        for key in keys:
            record = json.loads(next(artifacts.glob(f"*/{key}.receipt")).read_bytes())
            live = lookup(peer, key)
            decision = {"request_digest": live.get("request_digest"), "attempt_id": live.get("attempt_id"),
                        "outcome": "completed" if record["applied"] else "no_effect", "evidence": record["transaction"]}
            if record["applied"]:
                decision.update(status_code=record["status_code"], response=record["response"])
            decisions[key] = decision
        posted, voided = (decisions[key] for key in keys)
        live_refusal = resolve("posted", posted)
        owner.stop()
        (gates / "retire").touch()
        for call in calls:
            call.result(15)
        initial = [lookup(peer, key).get("state") for key in keys]
        wrong = resolve("voided", {**voided, "request_digest": posted["request_digest"]})
        applied = resolve("posted", posted)
        conflict = resolve("posted", {**posted, "status_code": 200})
        authorized = resolve("voided", voided)
        peer.stop()
        primary, replica = server(), server()
        replay = invoke(replica, "posted")
        changed_request = invoke(primary, "voided", "different")
        (gates / "retry").touch()
        retry = clients.submit(invoke, primary, "voided")
        wait(lambda: len(list(artifacts.glob("*/voided.receipt"))) == 2 or retry.done(), seconds=10)
        contender = invoke(replica, "voided")
        stale = resolve("voided", voided)
        (gates / "finish").touch()
        dispatch = retry.result(15)
        final = invoke(replica, "voided")
        effects = [json.loads(line) for path in artifacts.glob("*/appends.jsonl")
                   for line in path.read_text().splitlines()]
        expected_effects = [{"label": "posted", "transaction": posted["evidence"]},
                            {"label": "voided", "transaction": final[1].get("output", {}).get("token")}]
        states = [lookup(replica, key).get("state") for key in keys]
        observed = {"after_worker_exit": initial, "live_decision": live_refusal, "wrong_digest": wrong,
                    "decisions": [applied, authorized], "conflicting_decision": conflict, "stale_decision": stale,
                    "posted_replay": [replay[0], replay[1], replay[2].get("Idempotency-Replayed")],
                    "changed_request": changed_request[1].get("code"), "concurrent_retry": contender[1].get("code"),
                    "retry_status": dispatch[0], "retry_replayed": final[2].get("Idempotency-Replayed"),
                    "final_states": states, "appends": effects}
        passed = (initial == ["outcome_unknown"] * 2 and live_refusal == "in_progress"
                  and wrong == "idempotency_conflict" and conflict == "resolution_conflict" and stale == "attempt_changed"
                  and applied == authorized == "accepted" and replay[:2] == (posted["status_code"], posted["response"])
                  and replay[2].get("Idempotency-Replayed") == "true"
                  and changed_request[0] == 409 and changed_request[1].get("code") == "idempotency_conflict"
                  and contender[0] == 409 and contender[1].get("code") == "in_progress"
                  and dispatch[0] == 200 and dispatch[2].get("Idempotency-Replayed") == "false"
                  and final[:2] == dispatch[:2] and final[2].get("Idempotency-Replayed") == "true"
                  and states == ["completed"] * 2 and sorted(effects, key=lambda e: e["label"]) == expected_effects)
        return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory() as folder:
            result = observe(Path(folder))
    except Exception as exc:
        result = {"passed": False, "observed": {"error": f"{type(exc).__name__}: {exc}"}}
    print(json.dumps(result))
