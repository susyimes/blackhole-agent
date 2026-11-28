"""Follow a real two-step session live, reconnect to restarted peers, and cancel a running tool."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue
from threading import Thread

PROBE_TEXT = "console-elicit-018d65fd"
EXPECTED = {"reversed_text": PROBE_TEXT[::-1], "loud_text": PROBE_TEXT[::-1].upper()}
TOKEN = "session-stream-fixture"
HEARTBEAT_TOOL = """
import json, os, sys, time
from pathlib import Path
path = Path(os.environ["BLACKHOLE_EFFECT_DIR"]) / json.load(sys.stdin)["heartbeat_path"]
for n in range(1, 501):
    path.write_text(str(n), encoding="utf-8")
    time.sleep(0.05)
print(json.dumps({"beats": n}))
"""


def install_tools(root: Path) -> None:
    reverse = "print(json.dumps({'reversed_text': json.load(sys.stdin)['raw_text'][::-1]}))"
    upper = "print(json.dumps({'loud_text': json.load(sys.stdin)['reversed_text'].upper()}))"
    catalog = root / "capabilities"
    entries = {}
    for slug, source, needs, gives, examples in (
        ("text-reverser", "import json, sys\n" + reverse, "raw_text", "reversed_text", [("ab", "ba"), ("cd", "dc")]),
        ("upper", "import json, sys\n" + upper, "reversed_text", "loud_text", [("ab", "AB"), ("cd", "CD")]),
        ("heartbeat-hold", HEARTBEAT_TOOL, "heartbeat_path", "beats", [("a.txt", 500), ("b.txt", 500)]),
    ):
        folder = catalog / "absorbed" / slug
        folder.mkdir(parents=True)
        (folder / "tool.py").write_text(source, encoding="utf-8")
        manifest = {
            "schema_version": 1, "slug": slug, "name": slug, "command": ["python", "tool.py"],
            "requires": [needs], "provides": [gives],
            "cases": [{"input": {needs: value}, "expect": {gives: expected}} for value, expected in examples],
        }
        (folder / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
        entries["capability.absorbed-" + slug] = {"last_proof_exit_code": 0}
    (catalog / "ledger.json").write_text(json.dumps({"capabilities": entries}), encoding="utf-8")


@contextmanager
def server(root: Path, port: int = 0):
    import blackhole_agent

    env = {**os.environ, "PYTHONPATH": str(Path(blackhole_agent.__file__).resolve().parents[1])}
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve",
               "--root", str(root), "--port", str(port), "--token", TOKEN]
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # Own the serving interpreter's PID, retaining its venv through the Windows launcher setting.
        env["__PYVENV_LAUNCHER__"] = sys.executable
        command[0] = sys._base_executable
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as process:
        try:
            ready = Queue()
            Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
            yield json.loads(ready.get(timeout=15))["listening"]
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


@contextmanager
def response(port, method, path, body=None, headers=None):
    fields = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json", **(headers or {})}
    with closing(HTTPConnection("127.0.0.1", port, timeout=30)) as client:
        client.request(method, path, None if body is None else json.dumps(body), fields)
        with client.getresponse() as reply:
            yield reply


def request(port, method, path, body=None):
    with response(port, method, path, body) as reply:
        return reply.status, json.load(reply)


def stream(port, path, cursor=""):
    headers = {"Accept": "text/event-stream"}
    if cursor:
        headers["Last-Event-ID"] = cursor
    return response(port, "GET", path + "/events", headers=headers)


def read_to(reply, status):
    """Read dispatched SSE frames, retaining the actual wire ID for reconnect."""
    frames = []
    fields = {}
    for raw in reply:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line:
            key, sep, value = line.partition(":")
            if sep:
                fields[key] = value.lstrip(" ")
        elif "data" in fields:
            payload = json.loads(fields["data"])
            frames.append((fields.get("id", ""), fields.get("event"), payload))
            if payload["status"] == status:
                return frames
            if payload["status"] in {"solved", "cancelled", "failed", "unsolvable"}:
                raise ValueError(f"expected {status}, received {payload['status']}: {payload.get('error')}")
            fields = {}
    raise ValueError(f"stream ended before {status}")


def transitions(frames):
    # An older server exposed only the last transition of a snapshot.
    return [row for _, _, data in frames for row in data.get("transitions", [data["transition"]])]


def read_beats(path):
    try:
        return int(path.read_text(encoding="utf-8") or "0")
    except (FileNotFoundError, ValueError):
        return 0


def cancel_running_tool(port, artifacts):
    code, created = request(port, "POST", "/sessions", {
        "initial_state": {"heartbeat_path": "heartbeat.txt"}, "goal": ["beats"],
    })
    path = "/sessions/" + created["session"]["session_id"]
    with stream(port, path) as reply:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            heartbeat = next(artifacts.glob("*/heartbeat.txt"), None)
            if heartbeat and read_beats(heartbeat) > 0:
                break
            time.sleep(0.05)
        else:
            raise ValueError("the heartbeat tool never wrote its artifact")
        first = read_beats(heartbeat)
        deleted, _ = request(port, "DELETE", path)
        last = read_to(reply, "cancelled")[-1][2]
        after = read_beats(heartbeat)
        time.sleep(0.8)
        return (code == reply.status == deleted == 200 and first > 0 and last["status"] == "cancelled"
                and after > 0 and read_beats(heartbeat) == after)


def observe(root, observed):
    install_tools(root)
    artifacts = root / ".blackhole-agent" / "invocation-artifacts"
    with server(root) as writer, server(root) as reader:
        with response(writer, "GET", "/console") as reply:
            page = reply.read().decode("utf-8")
            controls = ("function createSession()", "function supplySessionInput()", "function resumeSession()",
                        "function cancelSession()", "function watchSessionEvents()", 'postJSON("/sessions"',
                        "/input", "/resume", 'method: "DELETE"', "/events", "text/event-stream",
                        "capability.absorbed-text-reverser")
            observed["console"] = reply.status == 200 and "text/html" in reply.getheader("Content-Type", "") and all(
                control in page for control in controls
            )

        code, created = request(writer, "POST", "/sessions", {"initial_state": {}, "goal": list(EXPECTED)})
        initial = created["session"]
        path = "/sessions/" + initial["session_id"]
        observed["elicited"] = (code == 200 and initial["status"] == "awaiting_input"
                               and initial["pending_keys"] == ["raw_text"] and not initial["steps"]
                               and not any(artifacts.glob("*")))
        unknown, _ = request(writer, "GET", "/sessions/missing-session/events")
        refused, error = request(writer, "GET", path + "/events")
        observed["requires_stream"] = (unknown == 404 and refused == 406
                                       and error.get("error") == "session_get_events_requires_event_stream")

        with stream(writer, path) as first:
            prefix = read_to(first, "awaiting_input")
        cursor = prefix[-1][0]
        with stream(reader, path, cursor) as live:
            supplied, _ = request(writer, "POST", path + "/input", {"input": {"raw_text": PROBE_TEXT}})
            live_frames = read_to(live, "solved")
        observed["cancelled_heartbeat"] = cancel_running_tool(writer, artifacts)
        code, follow = request(writer, "POST", "/invoke", {
            "capability_id": "capability.absorbed-text-reverser", "input": {"raw_text": PROBE_TEXT},
        })
        observed["follow_up_invoke"] = code == 200 and follow.get("output") == {"reversed_text": EXPECTED["reversed_text"]}

    with server(root, reader) as restarted_reader, server(root, writer) as restarted_writer:
        observed["restarted_on_original_ports"] = (restarted_reader, restarted_writer) == (reader, writer)
        code, result = request(restarted_writer, "GET", path)
        final = result["session"]
        with stream(restarted_reader, path, cursor) as resumed:
            replay = read_to(resumed, "solved")
        terminal = replay[-1][0]
        with stream(restarted_writer, path, terminal) as consumed:
            observed["terminal_reconnect_http"] = consumed.status
            empty = consumed.status == 204 and consumed.read() == b""

    prefix_rows = transitions(prefix)
    live_rows = transitions(live_frames)
    replay_rows = transitions(replay)
    observed.update(
        initial_sequences=[row["seq"] for row in prefix_rows],
        live_sequences=[row["seq"] for row in live_rows],
        reconnected_sequences=[row["seq"] for row in replay_rows],
        saved_kinds=[row["kind"] for row in final["transitions"]],
        final_output=replay[-1][2]["outcome"],
    )
    wanted = ["created", "elicited", "input_accepted", "planned", "step_completed", "step_completed", "solved"]
    frames = prefix + live_frames
    return (
        all(observed[key] for key in ("console", "elicited", "requires_stream", "cancelled_heartbeat", "follow_up_invoke"))
        and code == supplied == first.status == live.status == resumed.status == 200
        and observed["saved_kinds"] == wanted and prefix_rows == initial["transitions"]
        and prefix_rows + live_rows == final["transitions"] and replay_rows == live_rows
        and all(ident and event == "session" for ident, event, _ in frames + replay)
        and len({ident for ident, _, _ in frames}) == len(frames) and live_frames[-1][0] == terminal
        and live_frames[-1][2]["outcome"] == final["outcome"] == observed["final_output"] == EXPECTED
        and empty and observed["restarted_on_original_ports"]
    )


def main():
    observations = {}
    try:
        with tempfile.TemporaryDirectory(prefix="session-event-replay-") as directory:
            passed = observe(Path(directory), observations)
    except Exception as exc:
        observations["error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    return {"passed": passed, "observed": observations}


if __name__ == "__main__":
    print(json.dumps(main()))
