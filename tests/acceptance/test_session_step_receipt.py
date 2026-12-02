"""Recover an HTTP goal after process loss at each step handoff boundary."""

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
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
    elif interrupt in {"dispatch", "receipt"}:
        write_receipt = sessions.write_step_receipt

        def stop_before_receipt(path, body):
            if ("pending" if interrupt == "dispatch" else "step") in body:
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
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
        connection.request("GET" if payload is None else "POST", path,
                           None if payload is None else json.dumps(payload),
                           {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        response = connection.getresponse()
        body = json.load(response)
        return response.status, body.get("session", body)


def wait_for(read, ready):
    deadline = time.monotonic() + 35
    while True:
        value = read()
        if ready(value) or time.monotonic() >= deadline:
            return value
        time.sleep(0.03)


def crashed_session(root, boundary, auto):
    install_tools(root)
    with server(root, boundary) as port:
        payload = {"initial_state": {"label": "box"}, "goal": ["parcel"]}
        if auto:
            payload["resume_on_restart"] = True
        created, body = request(port, "/sessions", payload)
        if created != 200:
            raise RuntimeError(f"session creation failed: {body}")
        path = "/sessions/" + body["session_id"]
        if not wait_for((root / "halted").exists, bool):
            raise RuntimeError(f"session did not reach the {boundary} boundary")
        before = request(port, path)[1]
    if before["status"] != "running" or before["steps"]:
        raise RuntimeError(f"unexpected session before owner exit: {before}")
    return path, root / ".blackhole-agent" / "invocation-artifacts"


def observe(root, boundary, auto, observed):
    path, effects = crashed_session(root, boundary, auto)
    original = next(effects.glob("*/issued.json"), None)
    ticket = json.loads(original.read_bytes())["ticket"] if original else None
    observed["effect_before_restart"] = bool(ticket)
    if bool(ticket) != (boundary in {"checkpoint", "receipt"}):
        return False

    def resume(port, body):
        return request(port, path + "/resume", body)

    decision = None
    with ExitStack() as stack, ThreadPoolExecutor(2) as clients:
        peers = [stack.enter_context(ExitStack()) for _ in range(2)]
        port, replica = clients.map(lambda peer: peer.enter_context(server(root)), peers)
        orphan = request(port, path)[1]
        observed["after_restart"] = orphan["status"]
        if boundary in {"receipt", "invoke"}:
            pending = orphan.get("interruption")
            bare, refusal = resume(port, {})
            observed["bare_resume"] = bare
            observed["issued_after_bare"] = len(list(effects.glob("*/issued.json")))
            if (orphan["status"] != "interrupted" or request(replica, path)[1]["status"] != "interrupted"
                    or bare != 409 or refusal.get("error") != "session_reconciliation_required"
                    or pending != refusal.get("interruption") or not pending
                    or pending["provides"] != ["ticket"] or observed["issued_after_bare"] != int(bool(ticket))):
                return False
            decision = {"interruption_id": pending["interruption_id"],
                        "resolution": {"output": {"ticket": ticket}} if ticket else {"retry": True}}
            invalid = {**decision, "resolution": {"output": {"extra": 1}}}
            stale = {**decision, "interruption_id": "0" * 32}
            observed["invalid"], observed["stale"] = resume(port, invalid)[0], resume(port, stale)[0]
            observed["concurrent"] = list(clients.map(lambda peer: resume(peer, decision)[0], (port, replica)))
        elif not auto:
            observed["bare_resume"] = resume(port, {})[0]
            if orphan["status"] != "interrupted" or observed["bare_resume"] != 200:
                return False
        final = wait_for(lambda: request(replica, path)[1], lambda row: row["status"] != "running")
        issued = list(effects.glob("*/issued.json"))
        packed = list(effects.glob("*/packed.json"))
        observed.update(final=final["status"], outcome=final["outcome"], issued=len(issued), packed=len(packed))
        if final["status"] != "solved" or len(issued) != 1 or len(packed) != 1:
            return False
        ticket = ticket or json.loads(issued[0].read_bytes())["ticket"]
        delivered, artifact = request(port, f"/artifacts/{ticket}/issued.json")
    events = [row["kind"] for row in final["transitions"]]
    if decision:
        with server(root) as restarted:
            retry, replay = resume(restarted, decision)
            conflict, _ = resume(restarted, {**decision, "resolution": {"output": {"ticket": "other"}}})
        observed.update(replayed=retry, conflict=conflict)
        if (observed["invalid"], observed["stale"], observed["concurrent"], retry, conflict) != (422, 409, [200, 200], 200, 409):
            return False
        if replay["session_digest"] != final["session_digest"] or events.count("step_reconciled") != 1:
            return False
    return (observed["outcome"] == {"parcel": "packed/" + ticket}
            and delivered == 200 and artifact == {"label": "box", "ticket": ticket}
            and events.count("step_completed") == 2 and events.count("resumed") == 1)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        serve(Path(sys.argv[1]), sys.argv[2])
    else:
        observed = {}
        try:
            with tempfile.TemporaryDirectory() as folder:
                for name in ("manual_checkpoint", "dispatch", "checkpoint", "receipt", "invoke"):
                    boundary = name.removeprefix("manual_")
                    result = observed.setdefault(name, {})
                    result["passed"] = observe(Path(folder) / name, boundary, name == boundary, result)
                passed = all(result["passed"] for result in observed.values())
        except Exception as exc:
            passed = False
            observed["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"passed": passed, "observed": observed}))
