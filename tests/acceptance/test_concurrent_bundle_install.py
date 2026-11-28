"""Import competing freight tariffs through two HTTP servers and use them after restart."""

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

from blackhole_agent import capability_bundle


PREFIX = "capability.absorbed-"
TOOL = """import json, os, sys, time
from pathlib import Path
boxes = json.load(sys.stdin)["boxes"]
rate, gate = json.loads(Path("rate.json").read_bytes())
if gate and boxes == 1:
    # The fixture supplier releases the first quote from the tool's private scratch directory.
    requested = Path(os.environ["TMPDIR"]) / (gate + ".requested")
    requested.touch()
    deadline = time.monotonic() + 18
    while not requested.with_suffix(".released").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("rate supplier did not release the quote")
        time.sleep(0.02)
if boxes == 10000:
    packing_plan = bytearray(96 << 20)
print(json.dumps({"cents": boxes * rate}))
"""


def tariff(root, slug, rate, gate=""):
    tool = root / "capabilities" / "absorbed" / slug
    tool.mkdir(parents=True)
    (tool / "tool.py").write_text(TOOL, encoding="utf-8")
    (tool / "rate.json").write_text(json.dumps([rate, gate]), encoding="utf-8")
    manifest = {"schema_version": 1, "slug": slug, "name": slug, "command": ["python", "tool.py"],
                "requires": ["boxes"], "provides": ["cents"], "cases": [
                    {"input": {"boxes": n}, "expect": {"cents": n * rate}} for n in (1, 2)]}
    (tool / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
    entry = {"last_proof_exit_code": 0, "resource_limits": {"memory_bytes": 64 << 20}}
    (root / "capabilities/ledger.json").write_text(json.dumps({"capabilities": {PREFIX + slug: entry}}), encoding="utf-8")


def bundle(base, slug, rate, gate=""):
    origin = base / f"{slug}-{rate}"
    tariff(origin, slug, rate, gate)
    path = origin / "bundle.json"
    capability_bundle.export_capability_bundle(origin, PREFIX + slug, path)
    return json.loads(path.read_bytes())


@contextmanager
def serve(root, scratch):
    env = {k: v for k, v in os.environ.items() if not k.startswith("BLACKHOLE_")}
    env.update(PYTHONPATH=str(Path(capability_bundle.__file__).resolve().parents[1]),
               TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--root", str(root),
               "--port", "0", "--bundle-import", "--token", "tariff-fixture"]
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child, \
            ThreadPoolExecutor(1) as startup:
        try:
            line = startup.submit(child.stdout.readline).result(timeout=15)
            yield json.loads(line)["listening"]
        finally:
            child.kill()
            child.wait(timeout=10)


def post(port, endpoint, payload):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=25)) as client:
        client.request("POST", endpoint, json.dumps(payload),
                       {"Authorization": "Bearer tariff-fixture", "Content-Type": "application/json"})
        with client.getresponse() as response:
            return response.status, json.load(response)


def quote(port, slug, boxes=7):
    status, body = post(port, "/invoke", {"capability_id": PREFIX + slug, "input": {"boxes": boxes}})
    return [status, body.get("output", {}).get("cents", body.get("violation") or body.get("error"))]


@contextmanager
def awaiting_rate(scratch, gate, pending):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        marker = next(scratch.glob(f"*/{gate}.requested"), None)
        if marker:
            try:
                yield
            finally:
                marker.with_suffix(".released").touch()
            return
        if pending.done():
            raise RuntimeError(f"{gate} import finished before supplier release: {pending.result()}")
        time.sleep(0.02)
    raise TimeoutError(f"{gate} did not request its rate")


def main(observed):
    with tempfile.TemporaryDirectory(prefix="tariff-install-") as directory:
        base = Path(directory)
        root, scratch = base / "carrier", base / "scratch"
        scratch.mkdir()
        tariff(root, "packing", 1)
        freight = bundle(base, "freight", 3, "freight")
        duty = bundle(base, "duty", 4)
        slow = bundle(base, "express", 9, "express")
        fast = bundle(base, "express", 5)
        with serve(root, scratch) as first, serve(root, scratch) as second, ThreadPoolExecutor(1) as workers:
            pending = workers.submit(post, first, "/bundles", freight)
            with awaiting_rate(scratch, "freight", pending):
                observed["packing_limit"] = quote(second, "packing", 10000)
                observed["while_proving"] = quote(second, "packing")
                duty_status, _ = post(second, "/bundles", duty)
            observed["distinct_imports"] = [pending.result()[0], duty_status]
            pending = workers.submit(post, first, "/bundles", slow)
            with awaiting_rate(scratch, "express", pending):
                fast_status, _ = post(second, "/bundles", fast)
            slow_status, body = pending.result()
            observed["competing_imports"] = [fast_status, slow_status, body.get("error")]
        with serve(root, scratch) as restarted:
            observed["quotes_after_restart"] = {slug: quote(restarted, slug) for slug in
                                                ("freight", "duty", "express", "packing")}
    return observed == {
        "packing_limit": [502, "resource_limit"], "while_proving": [409, "resource_quarantined"],
        "distinct_imports": [200, 200], "competing_imports": [200, 409, "duplicate"],
        "quotes_after_restart": {"freight": [200, 21], "duty": [200, 28], "express": [200, 35],
                                 "packing": [409, "resource_quarantined"]},
    }


if __name__ == "__main__":
    observed = {}
    try:
        passed = main(observed)
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}))
