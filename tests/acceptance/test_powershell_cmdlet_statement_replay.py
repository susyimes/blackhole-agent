# replay-input: tests/acceptance/test_powershell_pipeline_replay.py
"""Replay Set-Location from missions 20261102T061647Z and 20261102T065739Z."""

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
    with tempfile.TemporaryDirectory(prefix="bh-cmdlet-") as directory:
        workspace = Path(directory)
        target = workspace / "cmdlet nest"
        target.mkdir()
        code = "import os,sys; sys.stdout.write('bh-cmdlet|' + os.getcwd()); raise SystemExit(3)"
        command = f"Set-Location {quote(str(target))}; {python} -c {quote(code)}"
        push = f"Push-Location {quote(str(target))}; {python} -c {quote('import sys; raise SystemExit(0)')}"
        quoted = f'{python} -c "import sys; raise SystemExit(0 if \'Set-Location\' == \'Set-Location\' else 1)"'
        chain = (f'set BH_CMDLET_MARK=bh-cmd-chain&& "{python}" -c "import os,sys; '
                 "raise SystemExit(0 if os.environ.get('BH_CMDLET_MARK')=='bh-cmd-chain' else 1)\"")
        passed, observed = fixture["observe_commands"](workspace, {
            "set_location": (command, 3, True), "quoted_cmdlet": (quoted, 0, False), "cmd_chain": (chain, 0, False),
        })
        _, marker, printed = observed["set_location"]["stdout"].partition("bh-cmdlet|")
        observed.update(
            cwd_matches=bool(marker) and Path(printed.strip()).resolve() == target.resolve(),
            bare_executable=" " not in python and "$" not in command and "&" not in command,
            other_cmdlets=all(unbound.powershell_replay_argv(text) is not None for text in (push, "Get-Location")),
        )
        return passed and all(observed[key] for key in ("cwd_matches", "bare_executable", "other_cmdlets")), observed


if __name__ == "__main__":
    fixture["print_outcome"](observe)
