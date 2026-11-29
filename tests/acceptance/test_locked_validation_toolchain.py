# replay-input: tests/acceptance/test_workspace_validation_toolchain.py
"""Validation uses the recorded dependency solution and stops before running stale checks."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import validation_env
from blackhole_agent.unbound import reproduce_validation


def observe(root):
    fixture = Path(validation_env.__file__).resolve().parents[2] / "tests/acceptance/test_workspace_validation_toolchain.py"
    fixture_tools = runpy.run_path(str(fixture))
    project, quote = fixture_tools["project"], fixture_tools["installed_quote"]
    peer = project(root / "old", "1.0", 7)
    workspace = project(root / "candidate", "2.0", 13)
    manifest = workspace / "pyproject.toml"
    original = manifest.read_bytes()
    stale = original.replace((workspace / "invoice_tool-2.0-py3-none-any.whl").as_uri().encode(),
                             (peer / "invoice_tool-1.0-py3-none-any.whl").as_uri().encode())
    lock = workspace / "uv.lock"
    trace = workspace / "checks.txt"
    (workspace / "check.py").write_text(
        "import sys\nfrom pathlib import Path\nfrom price_book import quote\n"
        "with Path('checks.txt').open('a') as log: print(sys.argv[1], quote(5), file=log)\n",
        encoding="ascii",
    )
    commands = ("python check.py first", "python check.py second")
    claims = tuple({"command": command, "exit_code": 0} for command in commands)

    def uv(*args):
        subprocess.run(["uv", *args], cwd=workspace, check=True, capture_output=True, timeout=25)

    def replay():
        trace.unlink(missing_ok=True)
        rows = reproduce_validation(workspace, claims, timeout=15)
        return {
            "commands_match": tuple(row["command"] for row in rows) == commands,
            "checks": trace.read_text().splitlines() if trace.exists() else [],
            "exits": [row["reproduced_exit_code"] for row in rows],
            "lock_unchanged": lock.read_bytes() == pinned,
            "setup_errors": [row.get("setup_error", "") for row in rows],
        }

    with patch.dict(os.environ, UV_OFFLINE="1", UV_CACHE_DIR=str(root / "cache"), UV_PYTHON=sys.executable,
                    UV_PROJECT=str(workspace), UV_WORKING_DIR=str(workspace),
                    UV_PROJECT_ENVIRONMENT=str(workspace / ".venv"), UV_PYTHON_DOWNLOADS="never"):
        uv("lock")
        pinned = lock.read_bytes()
        cold = replay()
        manifest.write_bytes(stale)
        uv("sync", "--extra", "dev")
        installed_before = quote(workspace)
        lock.write_bytes(pinned)
        stale_warm = replay()
        manifest.write_bytes(original)
        restored = replay()
        manifest.write_bytes(stale)
        (workspace / ".venv").rename(workspace / "saved-venv")
        stale_cold = replay()
    ran = ["first 65", "second 65"]
    passed = installed_before == 35 and all(
        result["checks"] == ran and result["exits"] == [0, 0] and not any(result["setup_errors"])
        for result in (cold, restored)
    ) and all(
        not result["checks"] and result["exits"] == [None, None]
        and all("lock" in error.lower() for error in result["setup_errors"])
        for result in (stale_warm, stale_cold)
    ) and all(result["commands_match"] and result["lock_unchanged"]
              for result in (cold, restored, stale_warm, stale_cold))
    return {"passed": passed, "observed": {"cold": cold, "restored": restored, "installed_before": installed_before,
                                           "stale_warm": stale_warm, "stale_cold": stale_cold}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-locked-toolchain-") as directory:
        print(json.dumps(observe(Path(directory).resolve())))
