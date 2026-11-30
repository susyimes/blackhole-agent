"""Observe short commands and complete PowerShell scripts larger than Windows argv."""

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from blackhole_agent.unbound import replay_validation_command


def observe():
    python = "'" + sys.executable.replace("'", "''") + "'"
    line = "多字节 payload ` \"quote\" 'percent %'"
    script = (
        "$payload = @'\n" + (line + "\n") * 1500 + "'@\n"
        "Add-Content -LiteralPath observed.txt -Value $payload -Encoding utf8\n"
    )
    cases = {
        "short_call": (f"& {python} -c 'print(31)'", 0, False),
        "short_failure": (f"& {python} -c 'raise SystemExit(3)'", 3, False),
        "missing": ("& './absent.exe' -c 'print(31)'", 1, False),
        "cmd": (f'set BH_PS_PROBE=1&& "{sys.executable}" -c "print(31)"', 0, False),
        "success": (script, 0, True),
        "native_failure": (script + f"& {python} -c 'raise SystemExit(13)'", 13, True),
        "explicit_exit": (script + "exit 14", 14, True),
        "invalid": (script + "if (", 1, False),
    }
    observations = {}
    passed = True
    with tempfile.TemporaryDirectory() as directory:
        for name, (command, exit_code, expects_output) in cases.items():
            root = Path(directory) / name
            root.mkdir()
            receipt = replay_validation_command(root, command, timeout=15)
            output = root / "observed.txt"
            lines = output.read_text(encoding="utf-8-sig").splitlines() if output.exists() else []
            expected = [line] * 1500 if expects_output else []
            observations[name] = {
                "exit": receipt["reproduced_exit_code"], "ok": receipt["ok"],
                "lines": len(lines), "output_matches": lines == expected,
            }
            passed &= receipt["reproduced_exit_code"] == exit_code and receipt["ok"] == (exit_code == 0)
            passed &= lines == expected
            if name in {"short_call", "cmd"}:
                passed &= receipt["stdout_tail"].strip() == "31"
    return {"passed": passed, "observed": observations}


@pytest.mark.skipif(os.name != "nt", reason="uses Windows PowerShell and cmd.exe")
def test_powershell_call_operator_replays_native_exit():
    result = observe()
    assert result["passed"], result


if __name__ == "__main__":
    try:
        print(json.dumps(observe()))
    except Exception as error:
        print(json.dumps({"passed": False, "observed": {"error": str(error)}}))
