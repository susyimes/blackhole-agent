# replay-input: tests/acceptance/test_workspace_validation_toolchain.py
"""Replay the same invoice code with offline dependency locks from two revisions."""

import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import behavior_acceptance
from blackhole_agent.acceptance_sweep import sweep_acceptance_probes
from blackhole_agent.regression_history import bisect_regression

PROBE = "tests/acceptance/test_price.py"
SCRIPT = """# replay-environment: uv-locked
# replay-input: wheels
import json, subprocess, sys
from invoice import quote
child = subprocess.check_output([sys.executable, '-I', '-c', 'from price_book import quote; print(quote(5))'])
totals = [quote(5), int(child)]
print(json.dumps({'passed': totals == [65, 65], 'observed': totals}))
"""


def observe(root):
    fixture = Path(behavior_acceptance.__file__).resolve().parents[2] / "tests/acceptance/test_workspace_validation_toolchain.py"
    project = runpy.run_path(str(fixture))["project"]
    repo = root / "invoice shop"
    for relative in ("src", "wheels", "tests/acceptance"):
        (repo / relative).mkdir(parents=True, exist_ok=True)
    (repo / PROBE).write_text(SCRIPT, encoding="utf-8")
    source, manifest, lock = (repo / name for name in ("src/invoice.py", "pyproject.toml", "uv.lock"))
    source.write_text("from price_book import quote\n", encoding="utf-8")

    def run(*command):
        return subprocess.check_output(command, cwd=repo, stderr=subprocess.PIPE, timeout=25).strip()

    def git(*args):
        return run("git", "-c", "user.name=Invoice Shop", "-c", "user.email=shop@example.invalid",
                   "-c", "commit.gpgSign=false", "-c", "core.hooksPath=.no-hooks", *args)

    git("init", "-q")
    with patch.dict(os.environ, UV_OFFLINE="1", UV_CACHE_DIR=str(root / "cache"), UV_PYTHON=sys.executable,
                    UV_PYTHON_DOWNLOADS="never"):
        for version, rate in (("1.0", 7), ("2.0", 13)):
            wheel, = project(root / version, version, rate).glob("*.whl")
            shutil.copyfile(wheel, repo / "wheels" / wheel.name)
            manifest.write_text('[project]\nname = "invoice-shop"\nversion = "1"\nrequires-python = ">=3.10"\n'
                                'dependencies = ["invoice-tool"]\n[tool.uv.sources]\n'
                                f'invoice-tool = {{path = "wheels/{wheel.name}"}}\n', encoding="utf-8")
            run("uv", "lock")
            if version == "1.0":
                old_lock = lock.read_bytes()
                git("add", "-A")
                git("commit", "-qm", "baseline invoice")
        baseline = git("rev-parse", "HEAD").decode("ascii")
        new_lock = lock.read_bytes()

        def replay():
            fingerprint = (source.read_bytes(), manifest.read_bytes(), lock.exists(), git("status", "--porcelain"))
            original_lock = lock.read_bytes() if lock.exists() else None
            report = behavior_acceptance.replay_behavior_acceptance(repo, "HEAD", PROBE, timeout=20)
            intact = fingerprint == (source.read_bytes(), manifest.read_bytes(), lock.exists(), git("status", "--porcelain"))
            return report, intact and original_lock == (lock.read_bytes() if lock.exists() else None)

        with patch.dict(os.environ, UV_PROJECT=str(root / "foreign project"),
                        UV_WORKING_DIR=str(root / "foreign project"), UV_PROJECT_ENVIRONMENT=str(root / "foreign venv"),
                        PYTHONHOME=str(root / "foreign python")):
            fixed, fixed_intact = replay()
            live = sweep_acceptance_probes(repo, timeout=20)["probes"][0]
            lock.write_bytes(old_lock)
            stale, stale_intact = replay()
            lock.unlink()
            missing, missing_intact = replay()
            lock.write_bytes(new_lock)
            git("add", "-A")
            git("commit", "-qm", "publish new pricing dependency")
            good = git("rev-parse", "HEAD").decode("ascii")
            git("checkout", baseline, "--", "pyproject.toml", "uv.lock")
            git("commit", "-qm", "restore old pricing dependency")
            bad = git("rev-parse", "HEAD").decode("ascii")
            history = bisect_regression(repo, PROBE, good, bad, timeout=20)
    totals = [fixed.get(side, {}).get("outcome", {}).get("observed") for side in ("baseline", "candidate")]
    stale_candidate = stale.get("candidate", {})
    intact = (all((fixed_intact, stale_intact, missing_intact)) and not (root / "foreign venv").exists()
              and not (repo / ".venv").exists() and not git("status", "--porcelain"))
    released = history.get("first_bad") == bad
    passed = (fixed["ok"] and totals == [[35, 35], [65, 65]] and old_lock != new_lock and intact
              and live["passed"] is True and live["observed"] == [65, 65] and released
              and not stale["ok"] and stale_candidate.get("status") == "invalid"
              and "lock" in stale_candidate.get("error", "").lower() and "outcome" not in stale_candidate
              and not missing["ok"] and "missing" in missing.get("error", "") and "uv.lock" in missing["error"])
    return {"passed": passed, "observed": {"totals": totals, "intact": intact, "error": fixed.get("error"),
            "live_total": live["observed"], "history_status": history.get("status"), "release_located": released,
            "stale": stale.get("error"), "missing": missing.get("error")}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-acceptance-lock-") as directory:
        try:
            result = observe(Path(directory).resolve())
        except (OSError, subprocess.SubprocessError) as error:
            result = {"passed": False, "observed": {"error": str(error), "stderr": repr(getattr(error, "stderr", ""))}}
        print(json.dumps(result))
