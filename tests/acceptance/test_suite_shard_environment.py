# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Exercise a local wheel replacement without changing the test checkout."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from runpy import run_path

import pytest

from blackhole_agent import suite_shards
from blackhole_agent.validation_env import venv_python


def observe(root):
    fixture_path = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    helpers = run_path(str(fixture_path))
    project = helpers["PromotionFixture"](root)
    project.write(".gitignore", "artifacts/\n.pytest_cache/\n")
    runner = root / "runner"
    project.run(sys.executable, "-m", "venv", "--without-pip", str(runner / ".venv")).check_returncode()
    python = venv_python(runner)
    site = project.run(str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))")
    site.check_returncode()
    Path(site.stdout.strip(), "fixture-pytest.pth").write_text(str(Path(pytest.__file__).resolve().parents[1]) + "\n",
                                                             encoding="utf-8")
    wheel = root / "shard_invoice_rates-1.0-py3-none-any.whl"
    install_command = ["uv", "pip", "install", "--offline", "--no-cache", "--reinstall", "--python", str(python), str(wheel)]
    marker = root / "replace-while-running"
    project.write("tests/test_invoice.py", f"""\
import subprocess
from pathlib import Path
from invoice_rates import quote

def test_total():
    assert quote(5) == 35
    if Path({str(marker)!r}).exists():
        subprocess.run({install_command!r}, check=True)
""")
    project.commit("Keep the invoice test fixed")

    def build(rate):
        helpers["write_wheel"](wheel, "shard-invoice-rates", "1.0", {"invoice_rates.py": f"def quote(n): return n * {rate}"})

    def install(rate):
        build(rate)
        project.run(*install_command).check_returncode()

    def run(*options):
        process = project.run(str(python), "-m", "blackhole_agent.suite_shards", "--shards", "1", *options)
        report = json.loads(process.stdout)
        row, = report["shards"]
        return [process.returncode, report["shards_resumed"], row["status"], row.get("failed_cases", [])]

    install(7)
    first, unchanged = run(), run()
    install(13)
    replaced, fresh = run(), run("--no-resume")
    install(7)
    restored = run()
    build(13)
    marker.touch()
    during = run("--no-resume")
    marker.unlink()
    after = run()
    clean = not project.git("status", "--porcelain", "--untracked-files=all")
    expected_failure = [1, 0, "failed", [{"nodeid": "tests/test_invoice.py::test_total", "phase": "call"}]]
    passed = (clean and first == restored == [0, 0, "passed", []] and unchanged == [0, 1, "passed", []]
              and replaced == fresh == after == expected_failure and during == [1, 0, "inputs_changed", []])
    return {"passed": passed, "observed": {"first": first, "unchanged": unchanged, "replaced": replaced,
            "fresh": fresh, "restored": restored, "during": during, "after": after, "checkout_clean": clean}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-shard-environment-") as directory:
        try:
            result = observe(Path(directory).resolve())
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result = {"passed": False, "observed": {"error": str(error), "stderr": getattr(error, "stderr", "")}}
        print(json.dumps(result))
