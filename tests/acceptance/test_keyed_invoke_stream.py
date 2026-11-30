"""Watch and recover a keyed invocation through the real HTTP service."""

import http.client
import json
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from queue import Queue

from blackhole_agent.capability_service import build_server

TOKEN = "keyed-stream-fixture"
KEY = "build-report"
TOOL = "capability.absorbed-report"
PAYLOAD = {"capability_id": TOOL, "input": {"title": "report"}}
EFFECTS = Path(".blackhole-agent/invocation-artifacts")


def install_tool(root):
    folder = root / "capabilities/absorbed/report"
    folder.mkdir(parents=True)
    (folder / "tool.py").write_text(
        "import json, os, sys, time\nfrom pathlib import Path\n"
        "title = json.load(sys.stdin)['title']\n"
        "print('rendering ' + title, file=sys.stderr, flush=True)\n"
        "time.sleep(2)\n"
        "(Path(os.environ['BLACKHOLE_EFFECT_DIR']) / 'finished.txt').write_text(title)\n"
        "print(json.dumps({'report': title.upper()}), flush=True)\n",
        encoding="utf-8",
    )
    manifest = dict(schema_version=1, slug="report", name="Report", command=["python", "tool.py"],
                    requires=["title"], provides=["report"], cases=[
                        {"input": {"title": title}, "expect": {"report": title.upper()}} for title in ("a", "b")])
    (folder / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "capabilities/ledger.json").write_text(
        json.dumps({"capabilities": {TOOL: {"last_proof_exit_code": 0}}}), encoding="utf-8",
    )


def worker(root):
    with build_server(root, token=TOKEN) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            print(server.server_port, flush=True)
            sys.stdin.read()
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def serving(root):
    with subprocess.Popen([sys.executable, __file__, "serve", str(root)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        try:
            output = Queue()
            threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
            yield int(output.get(timeout=10))
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@contextmanager
def request(port, path="/invoke", payload=PAYLOAD, *, stream=False, key=KEY):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        connection.request("GET" if payload is None else "POST", path,
                           body=None if payload is None else json.dumps(payload), headers={
                               "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
                               "Idempotency-Key": key, "Accept": "text/event-stream" if stream else "application/json",
                           })
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def events(response):
    for line in iter(response.readline, b""):
        if line.startswith(b"event: "):
            name = line.decode().split()[1]
            yield name, json.loads(response.readline().removeprefix(b"data: "))


def observe(root):
    install_tool(root)
    effects = root / EFFECTS
    lookup = f"/invocations/{KEY}"
    with serving(root) as port:
        with request(port, stream=True) as reply:
            observed = {"initial_status": reply.status, "initial_type": reply.headers.get("Content-Type"),
                        "initial_replayed": reply.headers.get("Idempotency-Replayed")}
            if observed["initial_type"] != "text/event-stream":
                return False, observed
            progress = any(name == "output" and "rendering report" in row["text"] for name, row in events(reply))
            observed.update(progress=progress, effect_before_drop=any(effects.glob("*/finished.txt")))
        with request(port) as reply:
            observed.update(duplicate_status=reply.status, duplicate_code=json.load(reply).get("code"))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with request(port, lookup, None) as reply:
                receipt = json.load(reply)
            if receipt.get("state") != "in_progress":
                break
            time.sleep(0.04)
    with serving(root) as port:
        with request(port) as reply:
            observed.update(json_replayed=reply.headers.get("Idempotency-Replayed"))
            saved = json.load(reply)
        with request(port, stream=True) as reply:
            observed.update(sse_replayed=reply.headers.get("Idempotency-Replayed"))
            replay_type = reply.headers.get("Content-Type")
            replayed = list(events(reply)) if replay_type == "text/event-stream" else []
        with request(port, payload={**PAYLOAD, "input": {"title": "other"}}, stream=True) as reply:
            observed.update(conflict_status=reply.status, conflict_code=json.load(reply).get("code"))
        invalid = {"capability_id": TOOL, "input": {}}
        with request(port, payload=invalid, stream=True, key="invalid-report") as reply:
            failure_stream = list(events(reply))
        with request(port, payload=invalid, key="invalid-report") as reply:
            failure = json.load(reply)
            observed.update(failure_replayed=reply.headers.get("Idempotency-Replayed"), failure_status=reply.status)
        observed["matching_error"] = failure_stream[-1:] == [("error", {**failure, "status_code": 422})]
    observed.update(receipt_state=receipt.get("state"), result=saved.get("output"),
                    replay_events=[name for name, _ in replayed],
                    effect_files=[path.read_text() for path in effects.glob("*/finished.txt")])
    passed = (observed["initial_status"] == 200 and observed["initial_replayed"] == "false" and
              progress and not observed["effect_before_drop"] and observed["duplicate_status"] == 409 and
              observed["duplicate_code"] == "in_progress" and receipt.get("state") == "completed" and
              receipt.get("status_code") == 200 and receipt.get("response") == saved and
              saved.get("output") == {"report": "REPORT"} and observed["json_replayed"] == "true" and
              observed["sse_replayed"] == "true" and replayed == [("result", saved)] and
              observed["effect_files"] == ["report"] and observed["conflict_status"] == 409 and
              observed["conflict_code"] == "idempotency_conflict" and observed["failure_status"] == 422 and
              observed["failure_replayed"] == "true" and observed["matching_error"])
    return passed, observed


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        worker(Path(sys.argv[2]))
    else:
        try:
            with tempfile.TemporaryDirectory() as folder:
                passed, observed = observe(Path(folder))
        except Exception as exc:
            passed, observed = False, {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps({"passed": passed, "observed": observed}))
