# replay-input: tests/acceptance/test_powershell_pipeline_replay.py
"""Reproduce the observed POSIX environment prefix on a native Windows replay."""

import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound

root = Path(unbound.__file__).resolve().parents[2]
fixture = run_path(str(root / "tests/acceptance/test_powershell_pipeline_replay.py"))


def observe():
    python = str(Path(sys.executable))
    value = "bh-posix-replay"
    mark = "b19004cb"
    success = (f'PYTHONPATH={value} BH_POSIX_PROBE={mark} "{python}" -c '
               "\"import os,sys; raise SystemExit(0 if os.environ.get('PYTHONPATH')=="
               f"'{value}' and os.environ.get('BH_POSIX_PROBE')=='{mark}' else 1)\"")
    failure = f'PYTHONPATH={value} "{python}" -c "import sys; raise SystemExit(3)"'
    quoted = (f'"{python}" -c "import os,sys; raise SystemExit(0 if '
              f"os.environ.get('BH_POSIX_PROBE')!='{mark}' else 1)\"")
    chain = (f'set BH_POSIX_MARK={mark}&& "{python}" -c "import os,sys; '
             f"raise SystemExit(0 if os.environ.get('BH_POSIX_MARK')=='{mark}' else 1)\"")
    stuck = f'PYTHONPATH={value}&& "{python}" -c "import sys; raise SystemExit(0)"'
    with tempfile.TemporaryDirectory(prefix="bh-posix-prefix-") as directory:
        return fixture["observe_commands"](Path(directory), {
            "environment_prefix": (success, 0, False),
            "native_failure": (failure, 3, False),
            "quoted_argument": (quoted, 0, False),
            "cmd_chain": (chain, 0, False),
            "ampersand_is_not_prefix": (stuck, None, False),
            "assignment_without_command": (f"PYTHONPATH={value}", None, False),
        })


if __name__ == "__main__":
    fixture["print_outcome"](observe)
