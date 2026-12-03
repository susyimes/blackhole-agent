"""Verify a replacement rate card while the controller still serves the original."""

import json
import os
import py_compile
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path

from blackhole_agent import capability_equivalence as equivalence


def observe(root):
    live, candidate = root / "live", root / "replacement"
    api = "from .rates import RATE\ndef quote(rate=RATE): return rate\n"
    for source in (live, candidate / "src"):
        package = source / "shipping_rates"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "api.py").write_text(api, encoding="ascii")
        (package / "rates.py").write_text("RATE = 7\n", encoding="ascii")
    sys.path.insert(0, str(live))
    from shipping_rates import api as serving

    probe = {"id": "shipping", "kind": "api-surface", "modules": ["shipping_rates.api"]}
    snapshot = equivalence.capture_snapshot("shipping", [probe], cwd=live)
    receipt = equivalence.write_snapshot(snapshot, root / "evidence")
    cli = [sys.executable, "-m", "blackhole_agent.capability_equivalence", "--verify", str(receipt),
           "--repo", str(candidate)]
    env = dict(os.environ, PYTHONPATH=str(Path(equivalence.__file__).resolve().parents[1]))

    def verify(timeout=15):
        return equivalence.verify_snapshot(snapshot, cwd=candidate, timeout=timeout)

    same = verify()["ok"]
    package = candidate / "src" / "shipping_rates"
    rates = package / "rates.py"
    stamp = rates.stat()
    py_compile.compile(str(rates), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    rates.write_text("RATE = 9\n", encoding="ascii")
    os.utime(rates, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    client = "import sys; sys.path.insert(0,'src'); from shipping_rates.api import quote; print(quote())"
    price = int(subprocess.check_output([sys.executable, "-I", "-B", "-X", f"pycache_prefix={root / 'client-cache'}",
                                         "-c", client], cwd=candidate, timeout=15))
    changed = verify()
    cli_changed = subprocess.run(cli, env=env, capture_output=True, timeout=20).returncode
    (package / "api.py").unlink()
    removed = verify()
    (package / "api.py").write_text(api, encoding="ascii")
    marker = candidate / "import-started"
    rates.write_text("import time\nfrom pathlib import Path\nPath('import-started').touch()\n"
                     "time.sleep(15)\nRATE = 7\n", encoding="ascii")
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(verify, timeout=3)
        while not marker.exists() and not pending.done():
            time.sleep(0.01)
        live_during_stall = marker.exists() and not pending.done() and import_module("shipping_rates.api") is serving
        live_price = serving.quote()
        stalled = pending.result()
    rates.write_text("RATE = 7\n", encoding="ascii")
    restored = verify()["ok"]
    cli_restored = subprocess.run(cli, env=env, capture_output=True, timeout=20).returncode
    observed = {"live_quote": live_price, "served_during_stall": live_during_stall, "candidate_quote": price, "unchanged": same,
                "changed": changed["drifted_probes"], "removed": removed["drifted_probes"],
                "import_timed_out": "TimeoutExpired" in stalled["probe_verdicts"][0].get("error", ""),
                "stalled": stalled["drifted_probes"], "restored": restored, "cli_exits": [cli_changed, cli_restored]}
    passed = (same and restored and live_during_stall and live_price == serving.quote() == 7 and price == 9
              and observed["import_timed_out"]
              and all(not verdict["ok"] and verdict["drifted_probes"] == ["shipping"]
                      for verdict in (changed, removed, stalled)) and observed["cli_exits"] == [1, 0])
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-rate-card-") as scratch:
        print(json.dumps(observe(Path(scratch))))
