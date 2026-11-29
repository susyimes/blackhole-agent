"""Kill a real session owner after a tool succeeds and before its step checkpoint."""

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from blackhole_agent.capability_service import build_server
from blackhole_agent.capability_sessions import SessionManager

TOKEN = "session-step-fixture"
PREFIX = """import json, os, sys
from pathlib import Path
data = json.load(sys.stdin)
folder = Path(os.environ["BLACKHOLE_EFFECT_DIR"])
"""


def install_tools(root):
    catalog = root / "capabilities"
    entries = {}
    for name, need, give, script in (
        ("issue", "label", "ticket", 'result = {"ticket": folder.name}\n'
         '(folder / "issued.json").write_text(json.dumps({**data, **result}))\n'),
        ("pack", "ticket", "parcel", 'result = {"parcel": "packed/" + data["ticket"]}\n'
         '(folder / "packed.json").write_text(json.dumps(result))\n'),
    ):
        tool = catalog / "absorbed" / name
        tool.mkdir(parents=True)
        (tool / "tool.py").write_text(PREFIX + script + "print(json.dumps(result))\n", encoding="utf-8")
        manifest = dict(schema_version=1, slug=name, name=name, command=["python", "tool.py"],
                        requires=[need], provides=[give], cases=[
                            {"input": {need: x}, "expect": {give: "unused"}} for x in ("one", "two")])
        (tool / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
        entries["capability.absorbed-" + name] = {"last_proof_exit_code": 0}
    (catalog / "ledger.json").write_text(json.dumps({"capabilities": entries}), encoding="utf-8")


def serve(root, interrupt):
    if interrupt:
        transition = SessionManager._transition

        def stop_before_checkpoint(self, record, kind, detail=None):
            if kind == "step_completed":
                (root / "at-checkpoint").touch()
                Event().wait(45)
            return transition(self, record, kind, detail)

        SessionManager._transition = stop_before_checkpoint
    with build_server(root, token=TOKEN) as server:
        print(server.server_port, flush=True)
        server.serve_forever()


@contextmanager
def server(root, interrupt=False):
    env = dict(os.environ)
    command = [sys.executable, __file__, str(root), str(int(interrupt))]
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        env["__PYVENV_LAUNCHER__"] = sys.executable
        command[0] = sys._base_executable
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as process:
        try:
            yield int(process.stdout.readline())
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def request(port, path, payload=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        connection.request("GET" if payload is None else "POST", path,
                           None if payload is None else json.dumps(payload),
                           {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.load(response)
    finally:
        connection.close()


def wait_for(read, ready):
    deadline = time.monotonic() + 35
    while True:
        value = read()
        if ready(value) or time.monotonic() >= deadline:
            return value
        time.sleep(0.03)


def observe(root):
    install_tools(root)
    effects = root / ".blackhole-agent" / "invocation-artifacts"
    with server(root, interrupt=True) as port:
        created, body = request(port, "/sessions", {"initial_state": {"label": "box"}, "goal": ["parcel"]})
        path = "/sessions/" + body["session"]["session_id"]
        if not wait_for((root / "at-checkpoint").exists, bool):
            raise RuntimeError("successful tool did not reach the checkpoint boundary")
        before = request(port, path)[1]["session"]
        original, = effects.glob("*/issued.json")
        ticket = json.loads(original.read_text())["ticket"]
    with server(root) as port:
        orphan = request(port, path)[1]["session"]
        resumed, _ = request(port, path + "/resume", {})
        final = wait_for(lambda: request(port, path)[1]["session"],
                         lambda row: row["status"] in {"solved", "failed"})
        delivered, artifact = request(port, f"/artifacts/{ticket}/issued.json")
    observed = dict(created=created, running=before["status"], before_steps=len(before["steps"]),
                    interrupted=orphan["status"], resumed=resumed, final=final["status"],
                    final_error=final["error"],
                    original_ticket=ticket, outcome=final["outcome"], delivered=delivered, artifact=artifact,
                    issued=len(list(effects.glob("*/issued.json"))), packed=len(list(effects.glob("*/packed.json"))),
                    step_events=sum(event["kind"] == "step_completed" for event in final["transitions"]))
    passed = (created == 200 and before["status"] == "running" and not before["steps"]
              and orphan["status"] == "interrupted" and resumed == 200 and final["status"] == "solved"
              and final["outcome"] == {"parcel": "packed/" + ticket} and delivered == 200
              and artifact == {"label": "box", "ticket": ticket}
              and (observed["issued"], observed["packed"], observed["step_events"]) == (1, 1, 2))
    return passed, observed


if __name__ == "__main__":
    if len(sys.argv) == 3:
        serve(Path(sys.argv[1]), sys.argv[2] == "1")
    else:
        try:
            with tempfile.TemporaryDirectory() as folder:
                passed, observed = observe(Path(folder))
        except Exception as exc:
            passed, observed = False, {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps({"passed": passed, "observed": observed}))
