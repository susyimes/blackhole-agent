# replay-input: tests/acceptance/test_powershell_validation_replay.py
"""Replay a PowerShell environment assignment without the call operator."""

from functools import partial
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound

root = Path(unbound.__file__).resolve().parents[2]
probe = run_path(str(root / "tests/acceptance/test_powershell_validation_replay.py"))
observe = partial(probe["observe"], call_operator=False)


if __name__ == "__main__":
    raise SystemExit(probe["main"](call_operator=False))
