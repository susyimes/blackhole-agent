"""Replay an environment assignment followed by a native validator."""

import json
import sys
import tempfile
from pathlib import Path


def observe(call_operator=True):
    from blackhole_agent.unbound import replay_validation_command

    def ps(value):
        return "'" + value.replace("'", "''") + "'"

    with tempfile.TemporaryDirectory(prefix="bh-ps-replay-") as directory:
        root = Path(directory)
        script = root / "child.py"
        script.write_text(
            "import os, sys\n"
            "got = os.environ.get('PYTHONPATH', '')\n"
            "print('PYPATH=' + got)\n"
            "raise SystemExit(0 if got == sys.argv[1] else 2)\n",
            encoding="utf-8",
        )
        python = f"& {ps(sys.executable)}" if call_operator else sys.executable
        assignment = f"$env:PYTHONPATH = {ps(directory)}; "
        missing = r"C:\no\such\blackhole-python.exe"
        if call_operator:
            missing = f"& {ps(missing)}"
        commands = {
            "powershell" if call_operator else "assignment": f"{assignment}{python} {ps(str(script))} {ps(directory)}",
            "failure": f"{assignment}{python} -c 'raise SystemExit(3)'",
            "missing": f"$env:PYTHONPATH = 'src'; {missing} 'x.py'",
            "cmd": f'set PYTHONPATH={directory}&& "{sys.executable}" "{script}" "{directory}"',
        }
        rows = {name: replay_validation_command(root, command, timeout=30) for name, command in commands.items()}
    first = next(iter(commands))
    observed = {f"{name}_{key}": row[field] for name, row in rows.items()
                for key, field in (("exit", "reproduced_exit_code"), ("ok", "ok"))}
    observed[f"{first}_saw_path"] = f"PYPATH={directory}" in rows[first]["stdout_tail"]
    if not call_operator:
        observed["call_operator_absent"] = "&" not in commands[first]
    passed = (observed[f"{first}_ok"] and observed[f"{first}_exit"] == 0 and observed[f"{first}_saw_path"]
              and observed.get("call_operator_absent", True) and observed["failure_exit"] == 3
              and not observed["failure_ok"] and observed["missing_exit"] not in (None, 0)
              and not observed["missing_ok"] and observed["cmd_exit"] == 0 and observed["cmd_ok"])
    return passed, observed


def main(call_operator=True):
    try:
        passed, observed = observe(call_operator)
    except Exception as exc:  # noqa: BLE001 - unmet outcome must still exit 0
        passed, observed = False, {"error": type(exc).__name__, "detail": str(exc)[:400]}
    print(json.dumps({"passed": passed, "observed": observed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
