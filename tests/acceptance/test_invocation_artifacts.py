# replay-input: tests/acceptance/test_scratch_disk_limit.py
"""Observe TEMP output harvesting and HTTP retrieval through an independent service."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from runpy import run_path

import blackhole_agent

PROBE_TEXT = "artifact-harvest-d97dc002"
EXPECTED_REVERSE = PROBE_TEXT[::-1]
MARKER = "BH-ARTIFACT-OK-d97dc002"
NESTED_MARKER = "BH-ARTIFACT-NESTED-d97dc002"
WRITER_ID = "capability.absorbed-artifact-writer"
REVERSE_ID = "capability.absorbed-text-reverser"

_WRITER_TOOL = r"""
import json, os, sys
from pathlib import Path
state = json.load(sys.stdin)
scratch = Path(os.environ.get("TEMP") or os.environ.get("TMP") or os.environ.get("TMPDIR") or ".")
(scratch / "report.txt").write_text(state["marker"], encoding="utf-8")
nested = scratch / "out"
nested.mkdir(exist_ok=True)
(nested / "note.txt").write_text(state["nested"], encoding="utf-8")
print(json.dumps({"saved": state["marker"]}))
"""

def _build_fixture_root(base: Path, fixture: dict) -> Path:
    root = base / "repo"
    write_tool, entry = fixture["_write_tool"], fixture["_ledger_entry"]
    write_tool(root, "artifact-writer", _WRITER_TOOL, ["marker", "nested"], ["saved"])
    write_tool(root, "text-reverser", fixture["_FAST_TOOL"], ["raw_text"], ["reversed_text"])
    capabilities = {
        WRITER_ID: entry(WRITER_ID, "probe artifact writer"),
        REVERSE_ID: entry(REVERSE_ID, "probe text reverser"),
    }
    (root / "capabilities" / "ledger.json").write_text(
        json.dumps({"schema_version": 1, "updated_at": "", "capabilities": capabilities}),
        encoding="utf-8",
    )
    return root


def request(port: int, path: str, payload: dict | None = None) -> tuple[int, bytes]:
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        if payload is None:
            client.request("GET", path)
        else:
            client.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
        reply = client.getresponse()
        return reply.status, reply.read()
    finally:
        client.close()


def document(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def artifact_names(rows: list) -> set[str]:
    return {row["name"] if isinstance(row, dict) else row for row in rows or ()}


def observe(port: int) -> dict[str, object]:
    health, health_body = request(port, "/health")
    status, result = request(port, "/invoke", {
        "capability_id": WRITER_ID, "input": {"marker": MARKER, "nested": NESTED_MARKER},
    })
    wrote = document(result)
    invocation = wrote.get("invocation_id")
    path = f"/artifacts/{invocation}"
    listing, listing_body = request(port, path)
    listed = document(listing_body)
    report, report_body = request(port, path + "/report.txt")
    note, note_body = request(port, path + "/out/note.txt")
    traversal, traversal_body = request(port, path + "/%2e%2e/ledger.json")
    missing, missing_body = request(port, "/artifacts/missing-invocation-id")
    follow, follow_body = request(port, "/invoke", {
        "capability_id": REVERSE_ID, "input": {"raw_text": PROBE_TEXT},
    })
    reversed_result = document(follow_body)
    files = {"report.txt", "out/note.txt"}
    checks = {
        "health": health == 200 and document(health_body).get("invocation_artifacts") is True,
        "write": (status == 200 and wrote.get("ok") is True and wrote.get("output") == {"saved": MARKER}
                  and isinstance(invocation, str) and bool(invocation) and files <= artifact_names(wrote.get("artifacts"))),
        "listing": (listing == 200 and listed.get("ok") is True and listed.get("invocation_id") == invocation
                    and files <= artifact_names(listed.get("files"))),
        "download": (report, report_body, note, note_body) == (200, MARKER.encode(), 200, NESTED_MARKER.encode()),
        "refuse": (traversal in (400, 404) and MARKER.encode() not in traversal_body
                   and missing == 404 and document(missing_body).get("ok") is False),
        "independent_tool": (follow == 200 and reversed_result.get("ok") is True
                             and reversed_result.get("output") == {"reversed_text": EXPECTED_REVERSE}
                             and "report.txt" not in artifact_names(reversed_result.get("artifacts"))),
    }
    statuses = [health, status, listing, report, note, traversal, missing, follow]
    return {"passed": all(checks.values()), "observed": {"checks": checks, "http_statuses": statuses}}


def main() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="invocation-artifacts-probe-", ignore_cleanup_errors=True) as scratch:
        helper = Path(blackhole_agent.__file__).resolve().parents[2] / "tests/acceptance/test_scratch_disk_limit.py"
        fixture = run_path(str(helper))
        root = _build_fixture_root(Path(scratch), fixture)
        command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve",
                   "--port", "0", "--root", str(root)]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            sink = {}
            reader = threading.Thread(target=fixture["_read_ready_line"], args=(process, sink), daemon=True)
            reader.start()
            try:
                reader.join(timeout=60)
                if ready := sink.get("ready"):
                    return observe(int(ready["listening"]))
                process.kill()
                _, stderr = process.communicate(timeout=10)
                return {"passed": False, "observed": {"startup": sink, "stderr": stderr[-2000:]}}
            finally:
                process.kill()
                process.wait(timeout=10)


if __name__ == "__main__":
    try:
        result = main()
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        result = {"passed": False, "observed": {"error": f"{type(exc).__name__}: {exc}"}}
    print(json.dumps(result, sort_keys=True))
