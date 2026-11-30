# replay-input: tests/acceptance/test_powershell_pipeline_replay.py
"""Replay the multiline variable call from mission 20261102T091949Z-5854d648."""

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
    marker = "bh-py-call"
    call = f"$py = {quote(python)}\n& $py -c "
    success = f'import sys; sys.stdout.write("{marker}"); raise SystemExit(0)'
    failure = "import sys; raise SystemExit(3)"
    chain = (f'set BH_PY_MARK={marker}&& "{python}" -c "import os,sys; '
             f"raise SystemExit(0 if os.environ.get('BH_PY_MARK')=='{marker}' else 1)\"")
    with tempfile.TemporaryDirectory(prefix="bh-py-call-") as directory:
        passed, observed = fixture["observe_commands"](Path(directory), {
            "variable_call": (call + quote(success), 0, True),
            "native_failure": (call + quote(failure), 3, True),
            "embedded_assignment": (f'"{python}" -c "import sys; s=\'$py = 1\'; raise SystemExit(0)"', 0, False),
            "cmd_chain": (chain, 0, False),
        })
    return passed and marker in observed["variable_call"]["stdout"], observed


if __name__ == "__main__":
    fixture["print_outcome"](observe)
