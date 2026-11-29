"""Observe callback traffic before and after restarting independent HTTP services."""

import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

SECRET = "callback-fixture-secret"
WINDOW = 6


@contextmanager
def service(root):
    import blackhole_agent

    env = {k: v for k, v in os.environ.items() if not k.startswith("BLACKHOLE_")}
    env["PYTHONPATH"] = str(Path(blackhole_agent.__file__).resolve().parents[1])
    ready = root / f"port-{time.monotonic_ns()}"
    with subprocess.Popen([sys.executable, __file__, "serve", str(root), str(ready)], cwd=root,
                          env=env, stdin=subprocess.DEVNULL) as process:
        try:
            deadline = time.monotonic() + 20
            while not ready.exists():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("service failed to open its HTTP port")
                time.sleep(0.02)
            yield f"http://127.0.0.1:{ready.read_text()}"
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def session(base, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    with urlopen(Request(base + "/sessions" + path, data, {"Content-Type": "application/json"}), timeout=5) as r:
        return json.load(r)["session"]


def wait_for(base, session_id, predicate, timeout=10):
    end = time.monotonic() + timeout
    while True:
        record = session(base, "/" + session_id)
        if predicate(record["notify"]) or time.monotonic() >= end:
            return record
        time.sleep(0.04)


def run():
    calls = {}
    early_date_retries = []
    unavailable_after = 0
    lock = threading.Lock()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal unavailable_after
            body = self.rfile.read(int(self.headers["Content-Length"]))
            signature = self.headers.get("X-Hub-Signature-256", "")
            with lock:
                history = calls.setdefault(self.path, [])
                now = time.monotonic()
                history.append((now, body, signature))
                early = now < history[0][0] + WINDOW
                status = {"/gone": 410, "/unavailable": 503, "/busy": 429 if early else 204}.get(self.path, 204)
                self.send_response(status)
                if len(history) == 1 and self.path == "/busy":
                    self.send_header("Retry-After", str(WINDOW))
                if self.path == "/unavailable":
                    if len(history) == 1:
                        unavailable_after = int(time.time()) + WINDOW
                        self.send_header("Retry-After", formatdate(unavailable_after, usegmt=True))
                    elif time.time() < unavailable_after:
                        early_date_retries.append(now)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *args):
            pass

    with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as peer:
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        root = Path(directory)
        ids = {}

        def create(base, name):
            record = session(base, "", {"goal": ["result"], "initial_state": {"result": name},
                             "notify_url": f"http://127.0.0.1:{peer.server_port}/{name}", "notify_secret": SECRET})
            ids[name] = record["session_id"]

        try:
            with service(root) as sender:
                for name in ("gone", "unavailable", "busy"):
                    create(sender, name)
                    wait_for(sender, ids[name], lambda n: n["last_status"] is not None)
            with ExitStack() as replicas:
                first, second = (replicas.enter_context(service(root)) for _ in range(2))
                create(second, "independent")
                wait_for(second, ids["independent"], lambda n: n["delivered"])
                wait_for(first, ids["busy"], lambda n: n["delivered"], timeout=WINDOW + 2)
                wait_for(second, ids["unavailable"], lambda n: n["attempts"] >= 4 and n["last_status"] == 503)
            with service(root) as restored:
                time.sleep(0.8)  # Allow a restarted sender to make an erroneous extra attempt.
                final = {name: session(restored, "/" + sid) for name, sid in ids.items()}
        finally:
            peer.shutdown()
    busy = calls.get("/busy", [])
    counts = {name: len(calls.get("/" + name, [])) for name in ids}
    offsets = [round(at - busy[0][0], 3) for at, _, _ in busy]
    signed = bool(busy) and all(
        body == busy[0][1] and sig == "sha256=" + hmac.digest(SECRET.encode(), body, "sha256").hex()
        for _, body, sig in busy
    )
    delivered = json.loads(busy[0][1]) if busy else {}
    independent = calls.get("/independent", [])
    during_wait = bool(independent and busy) and 0 <= independent[0][0] - busy[0][0] < WINDOW
    receipts = {name: [r["notify"]["attempts"], r["notify"]["last_status"], r["notify"]["delivered"]]
                for name, r in final.items()}
    passed = (counts == {"busy": 2, "gone": 1, "unavailable": 4, "independent": 1}
              and busy[1][0] - busy[0][0] >= WINDOW and not early_date_retries and signed and during_wait
              and delivered.get("session_id") == ids["busy"] and delivered.get("status") == "solved"
              and delivered.get("outcome") == {"result": "busy"}
              and delivered.get("session_digest") == final["busy"]["session_digest"]
              and receipts == {"busy": [2, 204, True], "gone": [1, 410, False],
                               "unavailable": [4, 503, False], "independent": [1, 204, True]})
    return {"passed": passed, "observed": {"posts": counts, "busy_seconds": offsets, "receipts": receipts,
            "early_http_date_retries": len(early_date_retries), "same_signed_body": signed,
            "unrelated_delivered_during_wait": during_wait}}


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        from blackhole_agent.capability_service import build_server

        with build_server(Path(sys.argv[2]), port=0) as server:
            ready = Path(sys.argv[3])
            writing = ready.with_suffix(".tmp")
            writing.write_text(str(server.server_port))
            writing.replace(ready)
            server.serve_forever()
    else:
        print(json.dumps(run()))
