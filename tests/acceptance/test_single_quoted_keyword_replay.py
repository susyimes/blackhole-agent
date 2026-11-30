# replay-input: tests/acceptance/test_powershell_pipeline_replay.py
"""Controller replay must keep a single-quoted pytest keyword as one argument.

Harvested login-audit validation used ``-k 'not builtin'``. cmd.exe treated
the quotes as characters, split on the space, and pytest exited 4 looking
for a file named ``builtin'``. The argument is rewritten to a cmd double
quoted token. The command stays on cmd.exe. An apostrophe that is already
inside double quotes is not rewritten, and a native exit 3 still surfaces.
"""

import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound

root = Path(unbound.__file__).resolve().parents[2]
fixture = run_path(str(root / "tests/acceptance/test_powershell_pipeline_replay.py"))


def observe() -> tuple[bool, dict]:
    python = str(Path(sys.executable).resolve())
    quoted_python = f'"{python}"'
    with tempfile.TemporaryDirectory(prefix="bh-single-quote-") as directory:
        root = Path(directory)
        test_file = root / "test_sample.py"
        test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        keyword = (
            f"{quoted_python} -m pytest \"{test_file}\" -q -p no:cacheprovider "
            "--noconftest -k 'not builtin'"
        )
        percent = (
            f"{quoted_python} -c \"import sys; expected = chr(49)+chr(48)+chr(48)+chr(37); "
            "raise SystemExit(0 if len(sys.argv) > 1 and sys.argv[1] == expected else 1)\" "
            "'100%'"
        )
        apostrophe = (
            f"{quoted_python} -c \"import sys; raise SystemExit(0 if "
            "'not builtin' == 'not builtin' else 1)\""
        )
        native = (
            f"{quoted_python} -c \"import sys; raise SystemExit(3)\" 'extra words'"
        )
        passed, observed = fixture["observe_commands"](root, {
            "keyword": (keyword, 0, False), "percent": (percent, 0, False),
            "apostrophe": (apostrophe, 0, False), "native": (native, 3, False),
        }, timeout=60)
    return passed and "builtin'" not in observed["keyword"]["stderr"], observed


if __name__ == "__main__":
    fixture["print_outcome"](observe)
