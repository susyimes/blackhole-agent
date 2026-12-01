"""Verify signed webhook admission, tool completion, and disabled routes over HTTP."""

import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue

import blackhole_agent

SECRET = "webhook-secret-a2f49846"
SHOUT_ID = "capability.absorbed-webhook-shout"
REVERSE_ID = "capability.absorbed-text-reverser"
PROBE_TEXT = "webhook-hooks-a2f49846"
SHOUT_INPUT = {"text": "blackhole unbound"}
SHOUT_OUTPUT = "BLACKHOLE UNBOUND!"

SHOUT_TOOL = """import json, sys, time
time.sleep(1.2)
print(json.dumps({"shout_output": json.load(sys.stdin)["text"].upper() + "!"}))
"""
REVERSE_TOOL = """import json, sys
print(json.dumps({"reversed_text": json.load(sys.stdin)["raw_text"][::-1]}))
"""


def install_catalog(root, enabled):
    tools = [(REVERSE_ID, REVERSE_TOOL, "raw_text", "reversed_text", {"ab": "ba", "cd": "dc"})]
    if enabled:
        tools.append((SHOUT_ID, SHOUT_TOOL, "text", "shout_output", {"ab": "AB!", "cd": "CD!"}))
    entries = {}
    for ident, source, key, output, examples in tools:
        slug = ident.removeprefix("capability.absorbed-")
        directory = root / "capabilities" / "absorbed" / slug
        directory.mkdir(parents=True)
        (directory / "tool.py").write_text(source, encoding="utf-8")
        manifest = {
            "schema_version": 1, "slug": slug, "name": slug, "command": ["python", "tool.py"],
            "requires": [key], "provides": [output],
            "cases": [{"input": {key: value}, "expect": {output: expected}} for value, expected in examples.items()],
        }
        (directory / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
        entries[ident] = {"id": ident, "last_proof_exit_code": 0}
    (root / "capabilities/ledger.json").write_text(json.dumps({"capabilities": entries}), encoding="utf-8")


@contextmanager
def serving(root, observed, *, enabled):
    install_catalog(root, enabled)
    argv = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--root", str(root), "--port", "0"]
    env = dict(os.environ, PYTHONPATH=str(Path(blackhole_agent.__file__).resolve().parents[1]),
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    for key in ("BLACKHOLE_WEBHOOK_SECRET", "BLACKHOLE_WEBHOOK_HOOK"):
        env.pop(key, None)
    if enabled:
        argv.extend(["--webhook-secret", SECRET, "--webhook-hook", "shout=" + SHOUT_ID])
    prefix = "" if enabled else "closed_"
    with subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            line = Queue()
            threading.Thread(target=lambda: line.put(process.stdout.readline()), daemon=True).start()
            ready = json.loads(line.get(timeout=30))
            observed[prefix + "ready"] = ready
            yield ready["listening"]
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            observed[prefix + "server_stderr"] = process.stderr.read()[-4000:]


def request(port, path, payload=None, *, signature=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
        client.request("GET" if body is None else "POST", path, body, headers)
        with client.getresponse() as response:
            return response.status, json.load(response)


def wait_for_result(port, run_id):
    deadline = time.monotonic() + 20
    while True:
        status, record = request(port, "/hooks/" + run_id)
        if status == 200 and record.get("status") in {"completed", "failed"}:
            return status, record
        if time.monotonic() >= deadline:
            return status, record
        time.sleep(0.1)


def observe(base, observed):
    checks = {}
    root = base / "repo"
    payload = {"input": SHOUT_INPUT}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.digest(SECRET.encode(), raw, "sha256").hex()

    with serving(root, observed, enabled=True) as port:
        status, health = request(port, "/health")
        observed.update(health_status=status, health=health, ready_webhook_hooks=observed["ready"].get("webhook_hooks"))
        checks["health_ok"] = status == 200 and health.get("webhook_hooks") is True

        started = time.perf_counter()
        status, accepted = request(port, "/hooks/shout", payload, signature=signature)
        elapsed = time.perf_counter() - started
        run_id = accepted.get("run_id")
        observed.update(post_status=status, accepted=accepted, post_elapsed_s=round(elapsed, 3))
        checks["post_ok"] = (status == 202 and accepted.get("ok") is True and accepted.get("status") == "accepted"
                             and isinstance(run_id, str) and bool(run_id) and elapsed < 1.0)
        status, completed = wait_for_result(port, run_id)
        observed.update(get_status=status, completed=completed)
        checks["complete_ok"] = (status == 200 and completed.get("status") == "completed"
                                 and (completed.get("output") or {}).get("shout_output") == SHOUT_OUTPUT)

        runs = root / ".blackhole-agent/webhook-runs"
        before = set(runs.glob("*.json"))
        for name, header in (("missing", None), ("wrong", "sha256=00")):
            status, record = request(port, "/hooks/shout", payload, signature=header)
            observed[name + "_status"], observed[name] = status, record
        checks["auth_ok"] = (observed["missing_status"] == observed["wrong_status"] == 401
                             and observed["missing"].get("error") == "webhook_signature_required"
                             and observed["wrong"].get("error") == "webhook_signature_invalid"
                             and set(runs.glob("*.json")) == before)

        status, record = request(port, "/hooks/unknown", payload, signature=signature)
        observed.update(unknown_status=status, unknown=record)
        checks["unknown_ok"] = status == 404 and record.get("error") == "hook_unknown"
        status, record = request(port, "/invoke", {"capability_id": REVERSE_ID, "input": {"raw_text": PROBE_TEXT}})
        observed.update(reverse_status=status, reversed=record)
        checks["reverse_ok"] = status == 200 and (record.get("output") or {}).get("reversed_text") == PROBE_TEXT[::-1]

    with serving(base / "closed", observed, enabled=False) as port:
        status, health = request(port, "/health")
        refused, record = request(port, "/hooks/shout", payload, signature=signature)
        observed.update(closed_health=health, closed_post_status=refused, closed_post=record)
        checks["closed_ok"] = (status == 200 and health.get("webhook_hooks") is False
                               and refused == 404 and record.get("error") == "webhook_disabled")
    observed["checks"] = checks
    return all(checks.values())


def main():
    observed = {"family": "invocation-webhooks"}
    try:
        with tempfile.TemporaryDirectory(prefix="invocation-webhooks-probe-") as directory:
            passed = observe(Path(directory), observed)
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
