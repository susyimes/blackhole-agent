# replay-input: tests/acceptance/test_concurrent_bundle_install.py
"""Quote through two live servers while competing suppliers replace a freight tariff."""

import json
import runpy
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from blackhole_agent import capability_bundle as bundles


TOOL = """import json, os, sys, time
from pathlib import Path
boxes = json.load(sys.stdin)["boxes"]
gate = "old-quote" if boxes == 11 else ("upgrade" if boxes == 1 and Path("hold-proof").exists() else "")
if gate:
    marker = Path(os.environ["TMPDIR"]) / (gate + ".requested")
    marker.touch()
    deadline = time.monotonic() + 20
    while not marker.with_suffix(".released").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(gate)
        time.sleep(0.02)
rate, _ = json.loads(Path("rate.json").read_bytes())
print(json.dumps({"cents": boxes * rate}))
"""
SLUG = "freight"
CAPABILITY = "capability.absorbed-" + SLUG


@contextmanager
def hold(scratch, gate, request):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        marker = next(scratch.glob("*/" + gate + ".requested"), None)
        if marker:
            try:
                yield True
            finally:
                marker.with_suffix(".released").touch()
            return
        if request.done():
            yield False
            return
        time.sleep(0.02)
    raise TimeoutError(gate)


def observe(base, observed):
    fixture = Path(bundles.__file__).resolve().parents[2] / "tests/acceptance/test_concurrent_bundle_install.py"
    api = runpy.run_path(str(fixture))
    serve, post, quote = (api[name] for name in ("serve", "post", "quote"))
    root, scratch = base / "carrier", base / "scratch"
    scratch.mkdir()

    def tariff(rate, *, gated=False, broken=False):
        source = base / str(rate)
        api["tariff"](source, SLUG, rate)
        tree = source / "capabilities/absorbed" / SLUG
        (tree / "tool.py").write_text(TOOL, encoding="utf-8")
        if gated:
            (tree / "hold-proof").touch()
        if broken:
            (tree / "rate.json").write_text("[0, false]", encoding="utf-8")
        path = source / "export.json"
        bundles.export_capability_bundle(source, CAPABILITY, path)
        return json.loads(path.read_bytes())

    original, slow, fast, invalid = tariff(3), tariff(5, gated=True), tariff(7), tariff(9, broken=True)

    def replace(port, new, current):
        status, body = post(port, "/bundles", {"bundle": new, "expected_bundle_digest": current["bundle_digest"]})
        return [status, body.get("error", "installed")]

    with serve(root, scratch) as first, serve(root, scratch) as second, ThreadPoolExecutor(2) as workers:
        observed["install"] = post(first, "/bundles", original)[0]
        old = workers.submit(quote, first, SLUG, 11)
        with hold(scratch, "old-quote", old) as held:
            observed["old_quote_held"] = held
            contender = workers.submit(replace, second, slow, original)
            with hold(scratch, "upgrade", contender) as proving:
                observed["overlapping_proof"] = proving
                observed["fast"] = replace(first, fast, original)
            observed["slow"] = contender.result(timeout=10)
            observed["new_quote"] = quote(second, SLUG, 13)
        observed["old_quote"] = old.result(timeout=10)
        observed["failed_proof"] = replace(second, invalid, fast)
        observed["after_refusal"] = quote(first, SLUG, 17)
    with serve(root, scratch) as restarted:
        observed["restart"] = quote(restarted, SLUG, 19)
    return observed == {
        "install": 200, "old_quote_held": True, "overlapping_proof": True,
        "fast": [200, "installed"], "slow": [409, "bundle_version_conflict"],
        "new_quote": [200, 91], "old_quote": [200, 33], "failed_proof": [400, "reproof_failed"],
        "after_refusal": [200, 119], "restart": [200, 133],
    }


def test_live_bundle_replacement(tmp_path):
    observed = {}
    assert observe(tmp_path, observed), observed


if __name__ == "__main__":
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="live-bundles-") as directory:
            passed = observe(Path(directory), observed)
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}))
