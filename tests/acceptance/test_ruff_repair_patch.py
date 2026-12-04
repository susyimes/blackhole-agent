# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Apply an archived promotion's repair to a second clone and run its public checks."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import suite_shards


def observe(root: Path):
    helpers = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helpers))["PromotionFixture"](root)
    fixture.write(".gitignore", "__pycache__/\n.pytest_cache/\n.ruff_cache/\n")
    fixture.write(".gitattributes", "invoice.py text eol=crlf\n")
    fixture.write("ruff.toml", 'unsafe-fixes = true\n[lint]\nextend-safe-fixes = ["F841"]\n')
    source = "def label():\n    return 'café'\n"
    public_test = "import invoice\n\ndef test_label():\n    assert invoice.label() == 'café'\n"
    fixture.write("invoice.py", source)
    fixture.write("tests/test_invoice.py", public_test)
    base = fixture.commit("published invoice")
    pytest_args = ["-m", "pytest", "-q", "tests"]
    lint_args = ["-m", "ruff", "check", "--no-fix", "--select", "F401,F841,F821", "invoice.py"]

    def archive(name, code, contract=public_test):
        fixture.write("invoice.py", code)
        fixture.write("tests/test_invoice.py", contract)
        commit = fixture.commit(name)
        checks = []
        for args in (pytest_args, lint_args):
            run = fixture.run(sys.executable, *args)
            checks.append(dict(command=["python", *args], returncode=run.returncode, stdout_tail=run.stdout[-1200:]))
        return dict(promoted=False, target_before=base, candidate_head=commit, health_checks=checks)

    safe = archive("unused import", "import math\n\n" + source)
    unused = archive("unused local", source.replace("    return", "    unused_rate = 8\n    return"))
    public_api = archive("import supplies a public API", "import math\n\n" + source,
                         public_test + "    assert invoice.math.isqrt(9) == 3\n")
    broken = archive("unknown price", source + "\ndef draft():\n    return UNKNOWN_PRICE\n")
    fixture.write("invoice.py", "# replacement catalog\n")
    fixture.commit("newer checkout")
    fixture.write("operator.txt", "keep me\n")
    initial = fixture.dirty(fixture.repo / "invoice.py")
    receipts_intact = []

    def repair(promotion, output, *options):
        payload = json.dumps({"promotion_result": promotion}).encode()
        fixture.receipt.write_bytes(payload)
        result = fixture.diagnose("--write-ruff-patch", str(output), *options)
        receipts_intact.append(fixture.receipt.read_bytes() == payload)
        return result

    def consumer(promotion, patch):
        clone = root / (patch.stem + "-consumer")
        fixture.git("clone", "-q", "--no-checkout", "--", str(fixture.repo), str(clone))
        fixture.git("-C", str(clone), "checkout", "-q", "--detach", promotion["candidate_head"])
        applied = fixture.run("git", "-C", str(clone), "apply", "--index", "--", str(patch))
        if applied.returncode:
            return {"apply_exit": applied.returncode, "error": applied.stderr[-300:]}
        validations = [subprocess.run([sys.executable, *args], cwd=clone, env=fixture.env, capture_output=True,
                                      timeout=30).returncode for args in (pytest_args, lint_args)]
        invoice = clone / "invoice.py"
        return {"changed_files": fixture.git("-C", str(clone), "diff", "--cached", "--name-only").splitlines(),
                "pytest_exit": validations[0], "ruff_exit": validations[1],
                "restored_source": invoice.is_file() and invoice.read_text(encoding="utf-8").lstrip("\n") == source}

    patch = root / "safe fix.patch"
    code, report = repair(safe, patch)
    original = [[check["returncode"] for check in r["health_checks"]] for r in (safe, unused, public_api, broken)]
    observed = {"archived_exits": original, "safe_export_exit": code}
    if code or not patch.is_file():
        return {"passed": False, "observed": {**observed, "output": report.get("error"), "patch": patch.is_file()}}
    good = consumer(safe, patch)
    second = root / "unused.patch"
    refused, _ = repair(unused, second)
    withheld = not second.exists()
    opted_in, _ = repair(unused, second, "--unsafe-fixes")
    explicit = consumer(unused, second) if second.is_file() else None
    regression = root / "regression.patch"
    failed, detail = repair(public_api, regression)
    unfixable = root / "unfixable.patch"
    rejected, _ = repair(broken, unfixable)
    original_patch = patch.read_bytes()
    occupied, _ = repair(unused, patch, "--unsafe-fixes")
    intact = (fixture.state() == initial and all(receipts_intact) and patch.read_bytes() == original_patch
              and (fixture.repo / "operator.txt").read_text() == "keep me\n")
    rerun = [row["exit_code"] for row in detail.get("checks", [])]
    expected = {"changed_files": ["invoice.py"], "pytest_exit": 0, "ruff_exit": 0, "restored_source": True}
    passed = (original == [[0, 1]] * 4 and good == explicit == expected and opted_in == 0
              and refused == failed == rejected == occupied == 1 and rerun == [1]
              and withheld and not regression.exists() and not unfixable.exists() and intact)
    return {"passed": passed, "observed": {**observed, "safe_consumer": good, "opt_in_consumer": explicit,
            "unsafe_withheld_by_default": withheld, "pytest_regression_exits": rerun,
            "regression_patch": regression.exists(), "unfixable_patch": unfixable.exists(), "operator_state_intact": intact}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-ruff-patch-") as directory:
        print(json.dumps(observe(Path(directory).resolve())))
