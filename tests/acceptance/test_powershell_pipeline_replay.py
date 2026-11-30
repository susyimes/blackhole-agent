"""Replay PowerShell pipelines, blocks and native cmd commands with their original exits."""

import json
import sys
from pathlib import Path

from blackhole_agent.unbound import powershell_replay_argv, replay_validation_command


def ps_quote(value):
    return "'" + value.replace("'", "''") + "'"


def observe_commands(root, commands, *, timeout=30):
    observed = {}
    passed = True
    for name, (command, expected_exit, powershell) in commands.items():
        receipt = replay_validation_command(root, command, timeout=timeout)
        code = receipt.get("reproduced_exit_code")
        routed = powershell_replay_argv(command) is not None
        matches_exit = code != 0 if expected_exit is None else code == expected_exit
        passed &= matches_exit and receipt.get("ok") is (expected_exit == 0) and routed is powershell
        observed[name] = dict(exit=code, powershell=routed, stdout=receipt.get("stdout_tail", "")[-400:],
                              stderr=receipt.get("stderr_tail", "")[-300:])
    return passed, observed


def print_outcome(observe):
    try:
        passed, observed = observe()
    except Exception as error:
        passed, observed = False, {"error": f"{type(error).__name__}: {error}"}
    print(json.dumps({"passed": passed, "observed": observed}))


def observe():
    python = str(Path(sys.executable).resolve())
    code = "import sys; raise SystemExit(3)"
    native = f'{python} -c "{code}"'
    chain = (f'set BH_REPLAY_PROBE=src&& "{python}" -c "import os,sys; '
             "raise SystemExit(0 if os.environ.get('BH_REPLAY_PROBE')=='src' else 4)\"")
    quoted = (f'{python} -c "import sys; raise SystemExit(0 if sys.argv[1] == chr(36)+\'env:FOO\' else 1)" '
              '"$env:FOO"')
    return observe_commands(Path(python).parent, {
        "pipeline": (f"{native} | Out-Null", 3, True),
        "foreach": (f"foreach ($i in 1) {{ {native} }}", 3, True),
        "try": (f"try {{ {native} }} catch {{ exit 9 }}", 3, True),
        "set_chain": (chain, 0, False),
        "quoted_dollar": (quoted, 0, False),
    })


if __name__ == "__main__":
    print_outcome(observe)
