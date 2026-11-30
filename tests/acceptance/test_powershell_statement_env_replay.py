# replay-input: tests/acceptance/test_powershell_pipeline_replay.py
"""Replay an environment assignment following another PowerShell statement."""

import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound

root = Path(unbound.__file__).resolve().parents[2]
fixture = run_path(str(root / "tests/acceptance/test_powershell_pipeline_replay.py"))


def observe():
    python = str(Path(sys.executable))
    quote = fixture["ps_quote"]
    success = 'import os,sys; raise SystemExit(0 if os.environ.get("BH_REPLAY_MARK")=="kept" else 4)'
    failure = "import sys; raise SystemExit(3)"
    with tempfile.TemporaryDirectory(prefix="bh-ps-stmt-") as directory:
        prefix = f"$py = {quote(python)}; Set-Location {quote(directory)}; $env:BH_REPLAY_MARK = 'kept'; & $py -c "
        return fixture["observe_commands"](Path(directory), {
            "assignment_after_statement": (prefix + quote(success), 0, True),
            "native_failure": (prefix + quote(failure), 3, True),
            "embedded_assignment": (f'"{python}" -c "import sys; s=\'; $env:FOO = 1\'; raise SystemExit(0)"', 0, False),
            "plain_native": (f'"{python}" -c "import sys; raise SystemExit(0)"', 0, False),
        })


if __name__ == "__main__":
    fixture["print_outcome"](observe)
