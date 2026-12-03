# replay-input: tests/acceptance/test_schedule_ownership.py
# replay-input: tests/acceptance/test_webhook_replay_guard.py
"""Drain two HTTP replicas, replace them, then count the real tool effects after resume."""

import json
import runpy
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from blackhole_agent import capability_service as service


def observe(root):
    fixtures = Path(service.__file__).resolve().parents[2] / "tests/acceptance"
    server = runpy.run_path(str(fixtures / "test_schedule_ownership.py"))["live_service"]
    hook = runpy.run_path(str(fixtures / "test_webhook_replay_guard.py"))
    hook["install_tool"](root)
    capability, operator, until = hook["CAPABILITY"], hook["TOKEN"], hook["until"]
    flags = ("--schedule", "--token", operator, "--token-scope", f"reader={capability}",
             "--webhook-secret", hook["SECRET"], "--webhook-hook", "issue=" + capability, "--max-inflight", "4")
    effects = root / ".blackhole-agent/invocation-artifacts"

    def call(peer, path, payload=None, *, key=None, token=operator):
        headers = {"Authorization": "Bearer " + token}
        if key:
            headers["Idempotency-Key"] = key
        return service._http_request_ex("GET" if payload is None else "POST", peer["url"] + path,
                                        payload, headers=headers, timeout=20)

    def invoke(peer, label, **options):
        return call(peer, "/invoke", {"capability_id": capability, "input": {"label": label}}, **options)

    def admission(peer, action, **options):
        status, body, _ = call(peer, "/admission", {"action": action}, **options)
        return [status, body.get("admission_state"), body.get("inflight")]

    def state(peer):
        body = call(peer, "/health")[1]
        return [body.get("admission_state"), body["inflight"]]

    def retry(peer):
        status, body, headers = invoke(peer, "manual", key="retain-key")
        return [status, body.get("violation"), headers.get("retry-after")]

    def labels():
        return sorted(path.name for label in ("lost-response", "webhook", "schedule", "manual")
                      for path in effects.glob("*/" + label))

    observed = {}
    with server(root, *flags) as owner, server(root, *flags) as peer, ThreadPoolExecutor(1) as clients:
        active = clients.submit(invoke, owner, "lost-response", key="active-request")
        marker, = until(lambda: list(effects.glob("*/lost-response")), bool, seconds=10)
        try:
            observed["scoped_drain"] = admission(owner, "drain", token="reader")[0]
            observed["drain"] = admission(peer, "drain")
            observed["owner"] = state(owner)
            observed["refused"] = retry(owner)
            code, delivery = hook["request"](peer["port"], "/hooks/issue", "webhook")
            created, schedule, _ = call(owner, "/schedules", {
                "capability_id": capability, "input": {"label": "schedule"}, "every_seconds": 86400,
            })
            observed["queued_http"] = [code, created]
            schedule_path, hook_path = "/schedules/" + schedule["schedule_id"], "/hooks/" + delivery["run_id"]
            observed["scoped_resume"] = admission(peer, "resume", token="reader")[0]
            store = root / ".blackhole-agent"
            with closing(sqlite3.connect(store / "invocation-receipts.sqlite3")) as database:
                database.execute("BEGIN IMMEDIATE")
                (marker.parent / "release").touch()
                until(lambda: any(store.glob("invocation-result-*.json")), bool, seconds=2)
                observed["saving_result"] = state(peer)
        finally:
            (marker.parent / "release").touch()
        result = active.result(timeout=10)
        observed["active_finished"] = (result[0] == 200 and result[1]["output"]["receipt"] == marker.read_text())
        observed["after_finish"] = until(lambda: state(peer), lambda row: row[1] == 0)

    with server(root, *flags) as replacement:
        observed["restart"] = state(replacement)
        status, saved_active, headers = invoke(replacement, "lost-response", key="active-request")
        observed["active_replayed"] = (status == 200 and saved_active == result[1]
                                       and headers.get("idempotency-replayed") == "true")
        observed["restart_refused"] = retry(replacement)
        independent = root / "independent"
        hook["install_tool"](independent)
        with server(independent, *flags) as other:
            other_result = invoke(other, "separate")[1]
            observed["independent"] = (other_result.get("output") or {}).get("issued")
        # Allow both the scheduler and the webhook retry timer to observe the available slots.
        observed["held_effects"] = until(labels, lambda found: found != ["lost-response"], seconds=1.3)
        saved = call(replacement, schedule_path)[1]
        observed["held_jobs"] = [call(replacement, hook_path)[1]["status"], saved["last_status"], saved["run_count"]]
        observed["deadline_preserved"] = saved["next_fire_at"] == schedule["next_fire_at"]
        observed["resume"] = admission(replacement, "resume")
        completed = until(lambda: call(replacement, hook_path)[1], lambda row: row["status"] == "completed")
        fired = until(lambda: call(replacement, schedule_path)[1], lambda row: row["run_count"] > 0)
        first, original, _ = invoke(replacement, "manual", key="retain-key")
        second, replay, headers = invoke(replacement, "manual", key="retain-key")
        observed["queued_results"] = [(completed.get("output") or {}).get("issued"),
                                      (fired.get("last_output") or {}).get("issued"), fired["run_count"]]
        observed["key_replayed"] = (first == second == 200 and bool(original.get("invocation_id"))
                                    and original.get("output", {}).get("issued") == "manual"
                                    and original == replay and headers.get("idempotency-replayed") == "true")
        observed["effects"] = labels()

    refusal = [429, "admission_draining", "1"]
    expected = {
        "scoped_drain": 403, "scoped_resume": 403, "drain": [200, "draining", 1], "owner": ["draining", 1],
        "active_finished": True, "active_replayed": True, "saving_result": ["draining", 1],
        "queued_http": [202, 201], "refused": refusal, "restart_refused": refusal, "independent": "separate",
        "after_finish": ["drained", 0], "restart": ["drained", 0], "held_effects": ["lost-response"],
        "deadline_preserved": True, "held_jobs": ["accepted", "pending", 0], "resume": [200, "open", 0],
        "queued_results": ["webhook", "schedule", 1], "key_replayed": True,
        "effects": ["lost-response", "manual", "schedule", "webhook"],
    }
    return {"passed": observed == expected, "observed": observed}


def test_drain_survives_replica_replacement(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
