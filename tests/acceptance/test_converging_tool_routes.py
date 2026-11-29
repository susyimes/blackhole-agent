"""Import a hexadecimal count through tools with interchangeable output contracts."""

import json
import tempfile
import threading
from collections import Counter
from http.client import HTTPConnection
from pathlib import Path

from blackhole_agent.capability_service import build_server


PARSERS = [f"base-{base:02}" for base in (*range(2, 11), 16)]
FORMATTER = "format-count"
PREFIX = "capability.absorbed-"
TOOL = """import json, os, sys
from pathlib import Path
name = sys.argv[1]
Path(os.environ['BLACKHOLE_EFFECT_DIR'], 'called').write_text(name)
data = json.load(sys.stdin)
if 'raw' in data:
    output = {'count': int(data['raw'], int(name.split('-')[1]))}
else:
    output = {'label': 'units=' + str(data['count'])}
print(json.dumps(output))
"""


def install(root):
    entries = {}
    for name in [*PARSERS, FORMATTER]:
        folder = root / "capabilities" / "absorbed" / name
        folder.mkdir(parents=True)
        (folder / "tool.py").write_text(TOOL, encoding="utf-8")
        source, target = ("count", "label") if name == FORMATTER else ("raw", "count")
        cases = [(i, f"units={i}") if name == FORMATTER else (str(i), i) for i in (0, 1)]
        (folder / "absorption.json").write_text(json.dumps({
            "schema_version": 1, "slug": name, "name": name, "command": ["python", "tool.py", name],
            "requires": [source], "provides": [target],
            "cases": [{"input": {source: x}, "expect": {target: y}} for x, y in cases],
        }), encoding="utf-8")
        entries[PREFIX + name] = {"id": PREFIX + name, "last_proof_exit_code": 0}
    (root / "capabilities/ledger.json").write_text(json.dumps({"capabilities": entries}), encoding="utf-8")


def calls(root):
    return Counter(p.read_text() for p in root.glob(".blackhole-agent/invocation-artifacts/*/called"))


def post(server, path, payload):
    client = HTTPConnection(*server.server_address, timeout=20)
    try:
        client.request("POST", path, json.dumps(payload),
                       {"Content-Type": "application/json", "Authorization": "Bearer probe"})
        response = client.getresponse()
        return response.status, json.load(response)
    finally:
        client.close()


def observe(root):
    install(root)
    with build_server(root, token="probe") as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            training = [post(server, "/invoke", {"capability_id": PREFIX + name, "input": {"raw": "2a"}})
                        for name in PARSERS]
            before = calls(root)
            goal = {"initial_state": {"raw": "2a"}, "goal": ["label"]}
            preview_status, preview = post(server, "/solve", {**goal, "dry_run": True})
            preview_calls = calls(root) - before
            status, live = post(server, "/solve", goal)
            executions = calls(root) - before
        finally:
            server.shutdown()
            thread.join()
    route = [PREFIX + name for name in (PARSERS[-1], FORMATTER)]
    statuses = [status for status, _ in training]
    unexpected = {name: reply for name, (_, reply) in zip(PARSERS[:-1], training)
                  if "invalid literal" not in reply.get("error", "")}
    observed = {"training_statuses": statuses, "training_calls": before, "unexpected_errors": unexpected,
                "preview_status": preview_status, "preview": preview.get("plan"),
                "preview_calls": preview_calls, "live_status": status, "live_plan": live.get("plan"),
                "outcome": live.get("outcome"), "executions": executions}
    passed = (statuses == [502] * 9 + [200] and not unexpected and training[-1][1].get("output") == {"count": 42}
              and before == Counter(PARSERS) and preview_status == 200
              and preview.get("plan") == route and not preview_calls and status == 200 and live.get("plan") == route
              and live.get("outcome") == {"label": "units=42"} and executions == Counter([PARSERS[-1], FORMATTER]))
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
    except Exception as exc:
        print(json.dumps({"passed": False, "observed": {"error": repr(exc)}}))
