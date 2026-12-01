# replay-input: tests/acceptance/test_durable_invocation.py
"""Recover keyed results through a new service after the receipt database refuses writes."""

import json
import runpy
import sqlite3
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from blackhole_agent import capability_service


TOOL = """import json, os, sys, time, uuid
from pathlib import Path
data = json.load(sys.stdin)
effect = {"saved": data["label"], "token": uuid.uuid4().hex}
directory = Path(os.environ.get("BLACKHOLE_EFFECT_DIR", "."))
with (directory / "appends.jsonl").open("a") as stream:
    print(json.dumps(effect), file=stream)
if data["mode"] == "fail":
    sys.exit("failed after append " + effect["token"])
if data["mode"] == "hold":
    gate = Path(data["gate"])
    (directory / "commit.ready").touch()
    deadline = time.monotonic() + 8
    while not gate.exists() and time.monotonic() < deadline:
        time.sleep(.01)
print(json.dumps(effect))
"""


def writer_active(connection):
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc):
            return True
        raise
    connection.rollback()
    return False


def observe(root):
    src = Path(capability_service.__file__).resolve().parents[1]
    fixture = runpy.run_path(str(src.parent / "tests/acceptance/test_durable_invocation.py"))
    fixture["fixture"](root)
    (root / "capabilities/absorbed/append-event/tool.py").write_text(TOOL, encoding="utf-8")
    request, mcp = fixture["request"], fixture["mcp_client"]
    gate = root / "capabilities/absorbed/append-event/finish"
    bodies = {key: {"capability_id": "capability.absorbed-append-event",
                    "input": {"label": key, "mode": mode, "gate": str(gate)}}
              for key, mode in (("http", "ok"), ("mcp", "ok"), ("failed", "fail"), ("locked", "hold"))}
    owner = fixture["Server"](src, root)
    try:
        request(owner.base, "POST", "/solve", {"initial_state": {"ready": True}, "goal": ["ready"]}, "initialize")
        db = root / ".blackhole-agent/invocation-receipts.sqlite3"
        with closing(sqlite3.connect(db)) as fault:
            fault.execute("CREATE TRIGGER result_outage BEFORE UPDATE OF response ON receipts "
                          "BEGIN SELECT RAISE(ABORT, 'receipt storage outage'); END")
        first = {k: request(owner.base, "POST", "/invoke", bodies[k], k)[0] for k in ("http", "failed")}
        first["mcp"] = mcp(owner.base)(bodies["mcp"], "mcp")[1].get("error", {}).get("data", {}).get("code")
        with closing(sqlite3.connect(db)) as reader, closing(sqlite3.connect(db, timeout=0)) as contender:
            reader.execute("DROP TRIGGER result_outage")
            with ThreadPoolExecutor(1) as clients:
                call = clients.submit(request, owner.base, "POST", "/invoke", bodies["locked"], "locked")
                if not fixture["wait_for"](lambda: any(root.glob(".blackhole-agent/invocation-artifacts/*/commit.ready"))):
                    raise RuntimeError("append tool did not start")
                # A real read transaction lets UPDATE finish but holds its COMMIT open.
                reader.execute("BEGIN")
                reader.execute("SELECT key FROM receipts").fetchall()
                gate.touch()
                if not fixture["wait_for"](lambda: writer_active(contender)):
                    raise RuntimeError("writer did not reach SQLite")
                owner.stop()
                first["locked"] = call.result(timeout=10)[0]
    finally:
        owner.stop()
    peer = fixture["Server"](src, root)
    try:
        lookup = request(peer.base, "GET", "/invocations/http")[1]
        http, failed = (request(peer.base, "POST", "/invoke", bodies[k], k) for k in ("http", "failed"))
        rpc = mcp(peer.base)(bodies["mcp"], "mcp")[1].get("result", {})
        locked = request(peer.base, "POST", "/invoke", bodies["locked"], "locked")
        error_lookup = request(peer.base, "GET", "/invocations/failed")[1]
        conflict = request(peer.base, "POST", "/invoke", bodies["failed"], "http")
    finally:
        peer.stop()
    effects = [json.loads(line) for file in root.rglob("appends.jsonl") for line in file.read_text().splitlines()]
    counts = Counter(row["saved"] for row in effects)
    by_label = {row["saved"]: row for row in effects}
    observed = {
        "initial": first, "replay_status": [http[0], failed[0]], "lookup_state": lookup.get("state"),
        "http_original": http[1].get("output") == by_label["http"] and lookup.get("response") == http[1],
        "http_replayed": http[2].get("Idempotency-Replayed") == "true",
        "mcp_original": rpc.get("structuredContent") == by_label["mcp"],
        "mcp_replayed": rpc.get("_meta", {}).get("idempotencyReplayed") is True,
        "killed_during_commit": first["locked"] == 0 and locked[0] == 200
                                and locked[2].get("Idempotency-Replayed") == "true"
                                and locked[1].get("output") == by_label["locked"],
        "failure_original": by_label["failed"]["token"] in json.dumps(failed[1])
                            and error_lookup.get("response") == failed[1],
        "failure_replayed": failed[2].get("Idempotency-Replayed") == "true",
        "conflict": [conflict[0], conflict[1].get("code")], "appends": dict(counts),
    }
    passed = (observed["replay_status"] == [200, 502] and observed["lookup_state"] == "completed"
              and all(observed[k] for k in ("http_original", "http_replayed", "mcp_original", "mcp_replayed",
                                            "failure_original", "failure_replayed", "killed_during_commit"))
              and observed["conflict"] == [409, "idempotency_conflict"]
              and counts == dict.fromkeys(bodies, 1))
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory() as directory:
            result = observe(Path(directory))
    except Exception as exc:
        result = {"passed": False, "observed": {"error": str(exc)}}
    print(json.dumps(result))
