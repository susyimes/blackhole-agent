"""Reconcile real goal tool effects at both sides of their saved-result boundary."""

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from blackhole_agent.capability_service import build_server
from blackhole_agent import capability_sessions as sessions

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
    def hang():
        (root / "halted").touch()
        Event().wait(45)

    if interrupt == "checkpoint":
        transition = sessions.SessionManager._transition

        def stop_before_checkpoint(self, record, kind, detail=None):
            if kind == "step_completed":
                hang()
            return transition(self, record, kind, detail)

        sessions.SessionManager._transition = stop_before_checkpoint
    elif interrupt == "receipt":
        write_receipt = sessions.write_step_receipt

        def stop_before_receipt(path, body):
            if "step" in body:
                hang()
            write_receipt(path, body)

        sessions.write_step_receipt = stop_before_receipt
    elif interrupt == "invoke":
        sessions.invoke_capability = lambda *args, **kwargs: hang()
    with build_server(root, token=TOKEN) as server:
        print(server.server_port, flush=True)
        server.serve_forever()


@contextmanager
def server(root, interrupt=""):
    env = dict(os.environ)
    command = [sys.executable, __file__, str(root), interrupt]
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


def crashed_session(root, boundary):
    install_tools(root)
    with server(root, boundary) as port:
        created, body = request(port, "/sessions", {"initial_state": {"label": "box"}, "goal": ["parcel"]})
        path = "/sessions/" + body["session"]["session_id"]
        if not wait_for((root / "halted").exists, bool):
            raise RuntimeError(f"session did not reach the {boundary} boundary")
        before = request(port, path)[1]["session"]
    if created != 200 or before["status"] != "running" or before["steps"]:
        raise RuntimeError(f"unexpected session before owner exit: {before}")
    return path, root / ".blackhole-agent" / "invocation-artifacts"


def observe(root, boundary, observed):
    path, effects = crashed_session(root, boundary)
    original = next(effects.glob("*/issued.json"), None)
    ticket = json.loads(original.read_bytes())["ticket"] if original else None

    def session(port):
        return request(port, path)[1]["session"]

    def resume(port, body):
        return request(port, path + "/resume", body)

    with server(root) as port:
        orphan = session(port)
        pending = orphan.get("interruption")
        bare, refusal = resume(port, {})
        observed.update(interrupted=orphan["status"], bare=bare, effect_before_resume=bool(ticket))
        if orphan["status"] != "interrupted":
            return False
        decision = None
        if boundary != "checkpoint":
            if bare == 200:
                wait_for(lambda: session(port)["status"], lambda status: status in {"solved", "failed"})
            observed["issued_after_bare"] = len(list(effects.glob("*/issued.json")))
            if (bare != 409 or refusal.get("error") != "session_reconciliation_required"
                    or pending != refusal.get("interruption") or not pending
                    or pending["provides"] != ["ticket"] or observed["issued_after_bare"] != int(bool(ticket))):
                return False
            decision = {"interruption_id": pending["interruption_id"],
                        "resolution": {"output": {"ticket": ticket}} if ticket else {"retry": True}}
            invalid = {**decision, "resolution": {"output": {"extra": 1}}}
            stale = {**decision, "interruption_id": "0" * 32}
            observed["invalid"], observed["stale"] = resume(port, invalid)[0], resume(port, stale)[0]
            with server(root) as replica, ThreadPoolExecutor(2) as clients:
                observed["concurrent"] = list(clients.map(lambda peer: resume(peer, decision)[0], (port, replica)))
                final = wait_for(lambda: session(replica), lambda row: row["status"] in {"solved", "failed"})
        else:
            final = wait_for(lambda: session(port), lambda row: row["status"] in {"solved", "failed"})
        issued = list(effects.glob("*/issued.json"))
        if not ticket and len(issued) == 1:
            ticket = json.loads(issued[0].read_bytes())["ticket"]
        observed.update(final=final["status"], outcome=final["outcome"], issued=len(issued),
                        packed=len(list(effects.glob("*/packed.json"))))
        delivered, artifact = request(port, f"/artifacts/{ticket}/issued.json")
    events = [row["kind"] for row in final["transitions"]]
    if decision:
        with server(root) as restarted:
            retry, replay = resume(restarted, decision)
            conflict, _ = resume(restarted, {**decision, "resolution": {"output": {"ticket": "other"}}})
        observed.update(replayed=retry, conflict=conflict)
        if (observed["invalid"], observed["stale"], observed["concurrent"], retry, conflict) != (422, 409, [200, 200], 200, 409):
            return False
        if replay["session"]["session_digest"] != final["session_digest"] or events.count("step_reconciled") != 1:
            return False
    return (bool(original) == (boundary != "invoke") and (decision is not None or bare == 200)
            and final["status"] == "solved" and observed["outcome"] == {"parcel": "packed/" + ticket}
            and delivered == 200 and artifact == {"label": "box", "ticket": ticket}
            and (observed["issued"], observed["packed"], events.count("step_completed")) == (1, 1, 2))


if __name__ == "__main__":
    if len(sys.argv) == 3:
        serve(Path(sys.argv[1]), sys.argv[2])
    else:
        observed = {}
        try:
            with tempfile.TemporaryDirectory() as folder:
                results = [observe(Path(folder) / boundary, boundary, observed.setdefault(boundary, {}))
                           for boundary in ("checkpoint", "receipt", "invoke")]
                passed = all(results)
        except Exception as exc:
            passed = False
            observed["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"passed": passed, "observed": observed}))
