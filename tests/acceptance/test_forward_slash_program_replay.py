# replay-input: tests/acceptance/test_powershell_pipeline_replay.py
"""Controller replay must start a relative program path that uses forward slashes.

Harvested 2026-10-10: ``.venv/Scripts/python.exe -m pytest ...`` was reported
with exit 0 from pwsh. cmd.exe treated ``/`` as a switch, executed ``.venv``,
and exited 1. The program token is rewritten to backslashes. The command is
not sent to pwsh. A backslash program and a quoted argument that contains a
slash keep their native exit codes.
"""

import sys
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound

root = Path(unbound.__file__).resolve().parents[2]
fixture = run_path(str(root / "tests/acceptance/test_powershell_pipeline_replay.py"))


def observe() -> tuple[bool, dict]:
    python = Path(sys.executable).resolve()
    root = python.parent.parent
    relative = python.relative_to(root).as_posix()
    if "/" not in relative:
        return False, {"error": "interpreter path has no relative slash to replay"}
    forward = f'{relative} -c "import sys; raise SystemExit(3)"'
    backward = str(python)
    quoted_program = f'"{backward}"' if " " in backward else backward
    native = f'{quoted_program} -c "import sys; raise SystemExit(3)"'
    slashed_argument = (
        f'{quoted_program} -c "import sys; raise SystemExit(0 if \'/\' in \'a/b\' else 1)"'
    )
    passed, observed = fixture["observe_commands"](root, {
        "forward": (forward, 3, False), "native": (native, 3, False), "argument": (slashed_argument, 0, False),
    })
    return passed, {"program": relative, **observed}


if __name__ == "__main__":
    fixture["print_outcome"](observe)
