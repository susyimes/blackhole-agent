# replay-input: tests/acceptance/test_webhook_replay_guard.py
# replay-input: tests/acceptance/test_token_scopes.py
"""Settle a lost webhook worker's actual receipt through independent HTTP replicas."""

import json
import runpy
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier

import blackhole_agent


def observe(root, stack):
    source = Path(blackhole_agent.__file__).resolve().parents[1]
    fixtures = source.parent / "tests/acceptance"
    hooks = runpy.run_path(str(fixtures / "test_webhook_replay_guard.py"))
    scopes = runpy.run_path(str(fixtures / "test_token_scopes.py"))
    hooks["install_tool"](root)
    request, token, label = hooks["request"], hooks["TOKEN"], "lost-worker"

    def replica(lifetime, *, operator=True):
        flags = ["--webhook-secret", hooks["SECRET"], "--webhook-hook", "issue=" + hooks["CAPABILITY"]]
        if operator:
            flags.extend(["--token", token, "--token-scope", "viewer=" + hooks["CAPABILITY"]])
        process, state = scopes["_start_plane"](source, root, flags)
        lifetime.callback(scopes["_stop_plane"], process)
        return state["ready"]["listening"], process

    owner, worker = replica(stack)
    admitted, job = request(owner, "/hooks/issue", label)
    run_id = job.get("run_id")
    if not run_id:
        return {"passed": False, "observed": {"admission": [admitted, job]}}
    run_path = "/hooks/" + run_id

    def settle(port, decision, credential):
        url = f"http://127.0.0.1:{port}{run_path}/reconcile"
        return scopes["_request"]("POST", url, decision, token=credential, timeout=5)

    artifacts = root / ".blackhole-agent/invocation-artifacts"
    marks = hooks["until"](lambda: list(artifacts.glob("*/" + label)), bool)
    if len(marks) != 1:
        return {"passed": False, "observed": {"admission": admitted, "effects_before_crash": len(marks)}}
    mark, = marks
    effect = {"issued": label, "receipt": mark.read_text(encoding="ascii")}
    decision = {"output": effect}
    live = settle(owner, decision, token)[0]
    worker.kill()
    worker.wait(timeout=5)
    (mark.parent / "release").touch()
    with ExitStack() as replicas:
        ports = [replica(replicas)[0] for _ in range(2)]
        peer = ports[0]
        interrupted = request(peer, run_path)[1].get("status")
        denied = [settle(peer, decision, credential)[0] for credential in ("", "viewer")]
        unconfigured, _ = replica(replicas, operator=False)
        denied.append(settle(unconfigured, decision, "")[0])
        before = request(peer, run_path)[1].get("status")
        barrier = Barrier(2)

        def confirm(port):
            barrier.wait(timeout=5)
            return settle(port, decision, token)

        with ThreadPoolExecutor(max_workers=2) as clients:
            replies = list(clients.map(confirm, ports))
        conflict = settle(peer, {"error": "receipt disputed"}, token)[0]
    replacement, _ = replica(stack)
    retry_code, retry = request(replacement, "/hooks/issue", label)
    read_code, saved = request(replacement, run_path)
    observed = {
        "admission": admitted, "live_decision": live, "before_operator": [interrupted, *denied, before],
        "operator_decisions": [code for code, _ in replies], "conflict": conflict,
        "both_received_saved_record": all(body == saved for _, body in replies),
        "redelivery": [retry_code, retry.get("run_id") == run_id],
        "after_restart": [read_code, saved.get("status"), saved.get("reconciled"), saved.get("output") == effect],
        "effects": len(list(artifacts.glob("*/" + label))),
    }
    passed = (
        admitted == 202 and live == 409 and observed["before_operator"] == ["interrupted", 401, 403, 403, "interrupted"]
        and observed["operator_decisions"] == [200, 200] and conflict == 409 and observed["both_received_saved_record"]
        and observed["redelivery"] == [409, True] and saved.get("run_id") == run_id
        and observed["after_restart"] == [200, "completed", True, True] and observed["effects"] == 1
    )
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        result = observe(Path(directory), stack)
    print(json.dumps(result))
