# replay-input: tests/acceptance/test_artifact_download_resume.py
"""Recover a tool's complete TEMP export through the public API after a restart."""

import http.client
import json
import os
import subprocess
import tempfile
from pathlib import Path
from runpy import run_path
from urllib.parse import quote

import blackhole_agent


COUNT = 535
CAP = 65_536
WRITER = "capability.absorbed-tile-export"
SOURCE = """import json, os, sys
from pathlib import Path
job = json.load(sys.stdin)
folder = Path(os.environ['TEMP']) / 'tiles +#' / '插图'
folder.mkdir(parents=True, exist_ok=True)
for i in range(job['count']):
    (folder / f'{i:04}.bin').write_bytes(i.to_bytes(2, 'big') + b'X' * job['padding'])
print(json.dumps({'written': job['count']}))
"""


def observe(root):
    helper = Path(blackhole_agent.__file__).resolve().parents[2] / "tests/acceptance/test_artifact_download_resume.py"
    client = run_path(str(helper))
    serving = client["serving"]
    tool = root / "capabilities/absorbed/tile-export"
    tool.mkdir(parents=True)
    (tool / "tool.py").write_text(SOURCE, encoding="utf-8")
    cases = [{"input": {"count": n, "padding": 0}, "expect": {"written": n}} for n in (1, 2)]
    (tool / "absorption.json").write_text(json.dumps(dict(schema_version=1, slug=tool.name, name="Tile export",
        command=["python", "tool.py"], requires=["count", "padding"], provides=["written"], cases=cases)))
    (root / "capabilities/ledger.json").write_text(json.dumps({"capabilities": {WRITER: {"last_proof_exit_code": 0}}}))

    def request(port, path, payload=None):
        method = "GET" if payload is None else "POST"
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=45)
        try:
            connection.request(method, path, payload, {**client["AUTH"], "Content-Type": "application/json"})
            with connection.getresponse() as response:
                return response.status, response.read()
        except OSError as exc:
            raise OSError(f"{method} {path}: {exc}") from exc
        finally:
            connection.close()

    def invoke(port, count, padding):
        payload = json.dumps({"capability_id": WRITER, "input": {"count": count, "padding": padding}})
        status, raw = request(port, "/invoke", payload)
        return status, json.loads(raw)

    expected = {f"tiles +#/插图/{i:04}.bin": i.to_bytes(2, "big") + b"XXX" for i in range(COUNT)}
    with serving(root) as (port, _):
        status, result = invoke(port, COUNT, 3)
        if status != 200:
            return False, {"invoke_status": status, "error": result.get("error")}
        listing = "/artifacts/" + result["invocation_id"]
        first = json.loads(request(port, listing)[1])
        rows = result["artifacts"][:]
        link = first_link = result.get("artifacts_next")
        same_preview = rows == first["files"] and link == first.get("next")
    pages, seen = [len(rows)], set()
    with serving(root) as (port, _):
        while link and link not in seen and len(pages) <= COUNT:
            seen.add(link)
            code, raw = request(port, link)
            if code != 200:
                return False, {"page_status": code, "page_sizes": pages}
            page = json.loads(raw)
            pages.append(len(page["files"]))
            rows.extend(page["files"])
            link = page.get("next")
        matched = 0
        for name, content in expected.items():
            file_status, body = request(port, listing + "/" + quote(name))
            if file_status == 200 and body == content:
                matched += 1
        over, rejected = invoke(port, 1, CAP + 1)
        saved = root / ".blackhole-agent/invocation-artifacts" / result["invocation_id"]
        (saved / "new.txt").write_bytes(b"new")
        stale = request(port, first_link)[0] if first_link else None
    exact = {row["name"]: row["bytes"] for row in rows} == {name: len(data) for name, data in expected.items()}
    observed = {"written": result["output"]["written"], "page_sizes": pages, "listed": len(rows),
                "exact_inventory": exact, "exact_downloads": matched, "last_file_http": file_status,
                "stale_cursor_status": stale,
                "over_budget": [over, rejected.get("violation")], "same_preview": same_preview}
    passed = (observed["written"] == len(rows) == COUNT and exact and same_preview and not link
              and all(0 < n <= 256 for n in pages) and matched == COUNT
              and stale == 409 and observed["over_budget"] == [502, "scratch_limited"])
    return passed, observed


if __name__ == "__main__":
    os.environ["BLACKHOLE_MAX_SCRATCH_BYTES"] = str(CAP)
    try:
        with tempfile.TemporaryDirectory() as folder:
            passed, observed = observe(Path(folder))
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        passed, observed = False, {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps({"passed": passed, "observed": observed}))
