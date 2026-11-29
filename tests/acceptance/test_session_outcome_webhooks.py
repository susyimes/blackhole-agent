"""Observe signed goal-session callbacks, retry, opt-out and follow-up tool invocation over HTTP."""

import hmac
import json
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SECRET = "session-notify-secret"
PROBE_TEXT = "session-notify-1d23b20b"
EXPECTED = {"reversed_text": PROBE_TEXT[::-1]}
CAPABILITY = "capability.absorbed-text-reverser"


def write_tool(root):
    folder = root / "capabilities" / "absorbed" / "text-reverser"
    folder.mkdir(parents=True)
    (folder / "tool.py").write_text(
        "import json, sys\nprint(json.dumps({'reversed_text': json.load(sys.stdin)['raw_text'][::-1]}))\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": 1, "slug": folder.name, "name": "probe text reverser", "command": ["python", "tool.py"],
        "requires": ["raw_text"], "provides": ["reversed_text"],
        "cases": [{"input": {"raw_text": s}, "expect": {"reversed_text": s[::-1]}} for s in ("ab", "cd")],
    }
    (folder / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
    entry = {
        "id": CAPABILITY, "name": manifest["name"], "kind": "python",
        "entry": "blackhole_agent.capability_absorption:demo_absorbed_steps", "proof_command": 'uv run python -c "pass"',
        "dependencies": [], "behavior_paths": [], "capability_delta": "", "tags": [],
        "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
        "last_proved_at": "2026-01-01T00:00:00Z", "last_proof_exit_code": 0,
    }
    (root / "capabilities" / "ledger.json").write_text(json.dumps({
        "schema_version": 1, "updated_at": "", "capabilities": {CAPABILITY: entry},
    }), encoding="utf-8")


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=10)


def request(method, url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(url, data, {"Content-Type": "application/json"}, method=method)
    try:
        response = urlopen(req, timeout=30)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


def create(base, url=None, *, text=PROBE_TEXT, secret=SECRET):
    payload = {"initial_state": {"raw_text": text}, "goal": ["reversed_text"]}
    if url:
        payload.update(notify_url=url, notify_secret=secret)
    return request("POST", base + "/sessions", payload)


def wait_session(base, session_id, *, delivered=False, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        status, body = request("GET", f"{base}/sessions/{session_id}")
        if status != 200:
            return {}
        record = body["session"]
        if record["status"] == "solved" and (not delivered or record.get("notify", {}).get("delivered")):
            return record
        if time.monotonic() >= deadline:
            return record
        time.sleep(0.04)


@contextmanager
def receiver(*, fail_first=False, acknowledge=None):
    arrivals, changed = [], threading.Condition()

    def items(count=0, timeout=5):
        with changed:
            changed.wait_for(lambda: len(arrivals) >= count, timeout=timeout)
            return list(arrivals)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            with changed:
                arrivals.append((raw, self.headers.get("X-Hub-Signature-256", "")))
                status = 503 if fail_first and len(arrivals) == 1 else 200
                changed.notify_all()
            if acknowledge is not None:
                acknowledge.wait(timeout=5)
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as base:
        try:
            yield base + "/hooks/session", items
        finally:
            if acknowledge is not None:
                acknowledge.set()


def verifies(secret, body, signature):
    expected = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    return hmac.compare_digest(expected, signature)


def main():
    from blackhole_agent.capability_service import build_server

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        write_tool(root)
        with serving(build_server(root, port=0)) as base:
            with receiver() as (url, items):
                status, body = create(base, url)
                created = body.get("session", {})
                sid = created.get("session_id")
                final = wait_session(base, sid, delivered=True)
                received = items()
                raw, signature = received[0] if received else (b"{}", "")
                payload = json.loads(raw)
                signature_ok = verifies(SECRET, raw, signature)
                wrong_rejected = bool(received) and not verifies("wrong-secret-value", raw, signature)
                delivered = bool(final.get("notify", {}).get("delivered"))
                digest_match = bool(final.get("session_digest")) and payload.get("session_digest") == final["session_digest"]
                outcome = {key: payload.get(key) for key in ("event", "session_id", "status", "outcome")}
                happy = (
                    status == 200 and bool(sid) and "notify_secret" not in created and created.get("notify_secret_present")
                    and final.get("status") == "solved" and final.get("outcome") == EXPECTED
                    and outcome == {"event": "session.terminal", "session_id": sid, "status": "solved", "outcome": EXPECTED}
                    and digest_match and signature_ok and wrong_rejected and delivered
                )

            with receiver(fail_first=True) as (url, items):
                retry_status, body = create(base, url)
                retry = wait_session(base, body.get("session", {}).get("session_id"), delivered=True)
                retry_count = len(items())
                retry_delivered = bool(retry.get("notify", {}).get("delivered"))

            with receiver() as (_, items):
                quiet_status, body = create(base)
                quiet_session = body.get("session", {})
                quiet = wait_session(base, quiet_session.get("session_id"))
                quiet_count = len(items(1, timeout=0.4))

            refused, error = create(base, "http://8.8.8.8/hooks/session")
            listed_status, listed = request("GET", base + "/sessions")
            follow_status, follow = request("POST", base + "/invoke", {
                "capability_id": CAPABILITY, "input": {"raw_text": PROBE_TEXT},
            })
    checks = {
        "signed_terminal_callback": bool(happy),
        "retry_after_503": retry_status == 200 and retry_count >= 2 and retry_delivered,
        "no_notify_stays_silent": (
            quiet_status == 200 and quiet.get("status") == "solved" and quiet.get("outcome") == EXPECTED
            and not quiet_session.get("notify_url") and quiet_count == 0
        ),
        "non_loopback_refused": refused == 422 and listed_status == 200 and listed.get("count") == 3,
        "follow_up_invoke_ok": follow_status == 200 and follow.get("output") == EXPECTED,
    }
    return {"passed": all(checks.values()), "observed": {
        "family": "session-outcome-webhooks", "checks": checks, "create_status": status,
        "secret_leaked": "notify_secret" in created, "secret_present": bool(created.get("notify_secret_present")),
        "solved_status": final.get("status"), "solved_outcome": final.get("outcome"), "delivery_count": len(received),
        "payload": {**outcome, "digest_match": digest_match},
        "signature_ok": signature_ok, "wrong_secret_rejected": wrong_rejected, "delivered_flag": delivered,
        "retry_status": retry_status, "retry_delivery_count": retry_count, "retry_delivered": retry_delivered,
        "quiet_status": quiet_status, "quiet_solved": quiet.get("status"), "quiet_deliveries": quiet_count,
        "refuse_status": refused, "refuse_error": error.get("error"), "listed_count_after_refuse": listed.get("count"),
        "follow_status": follow_status, "follow_output": follow.get("output"),
    }}


if __name__ == "__main__":
    try:
        verdict = main()
    except Exception as error:
        verdict = {"passed": False, "observed": {"family": "session-outcome-webhooks", "fatal": str(error)}}
    print(json.dumps(verdict))
