# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Replay a real Ruff refusal after its candidate checkout has been removed."""

import json
import runpy
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


def observe(root):
    helper = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = runpy.run_path(str(helper))["PromotionFixture"](root, XDG_CONFIG_HOME=str(root / "config"))
    repo = fixture.repo
    config = repo / "ruff.toml"
    config.write_text('fix = true\n[lint]\nselect = ["F821"]\n', encoding="ascii")
    source = repo / "pricing.py"
    source.write_text("import unused\nprint(missing_shared)\nprint(missing_old)\n", encoding="ascii")
    target = fixture.commit("old catalog")
    source.write_text("import unused\n# prices\n\nprint(missing_shared)\nprint(missing_new)\n", encoding="ascii")
    candidate = fixture.commit("rejected catalog")
    refusal = fixture.run(sys.executable, "-I", "-m", "ruff", "check", ".")
    source.write_text("print('current catalog')\n", encoding="ascii")
    fixture.commit("replacement catalog")
    source.write_text("staged change\n", encoding="ascii")
    fixture.git("add", "pricing.py")
    source.write_text("unstaged change\n", encoding="ascii")

    check = {"returncode": refusal.returncode, "command": ["uv", "run", "ruff", "check", "."],
             "stdout_tail": refusal.stdout[-200:]}
    initial = fixture.state()
    code, report = fixture.replay(target, candidate, check)
    unknown_code, unknown = fixture.replay(target, "a" * len(candidate), check)
    findings = sorted((item["outcome"], *[
        [row["filename"], row["code"], row["location"]["row"], row["message"]] if row else None
        for row in (item["target"], item["candidate"])
    ]) for item in report.get("lint", {}).get("findings", []))
    old = ["pricing.py", "F821", 2, "Undefined name `missing_shared`"]
    expected = [("inherited", old, [*old[:2], 4, old[-1]]),
                ("introduced", None, ["pricing.py", "F821", 5, "Undefined name `missing_new`"]),
                ("resolved", ["pricing.py", "F821", 3, "Undefined name `missing_old`"], None)]
    preserved = fixture.state() == initial
    passed = (refusal.returncode == 1 and code == 0 and report.get("ok") is True and findings == expected
              and report["target"]["commit"] == target and report["candidate"]["commit"] == candidate
              and unknown_code == 1 and unknown.get("ok") is False and preserved)
    return {"passed": passed, "observed": {"findings": findings, "original_exit": refusal.returncode,
            "replay_exit": code, "missing_commit_exit": unknown_code, "checkout_preserved": preserved}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="promotion-lint-") as directory:
        print(json.dumps(observe(Path(directory))))
