# replay-input: tests/acceptance/test_agent_shell_fallback_replay.py
"""A failed unclassified PowerShell comparison preserves exit five."""

from functools import partial
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound

root = Path(unbound.__file__).resolve().parents[2]
probe = run_path(str(root / "tests/acceptance/test_agent_shell_fallback_replay.py"))
observe = partial(probe["observe"], rejected_case=True)


def test_rejected_cmd_launch_keeps_agent_shell_exit():
    passed, observed = observe()
    assert passed, observed


if __name__ == "__main__":
    raise SystemExit(probe["main"](rejected_case=True))
