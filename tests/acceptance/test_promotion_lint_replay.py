"""Replay a real Ruff refusal after its candidate checkout has been removed."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import suite_shards


def observe(root):
    repo, receipt = root / "repo", root / "pass.json"
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "RUFF_"))}
    env.update(PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTHONUTF8="1",
               XDG_CONFIG_HOME=str(root / "config"))

    def run(*args):
        return subprocess.run(args, cwd=repo, env=env, capture_output=True, encoding="utf-8", timeout=30)

    def git(*args):
        result = run("git", *args)
        result.check_returncode()
        return result.stdout.strip()

    def commit(message):
        git("add", ".")
        git("-c", "user.name=Replay", "-c", "user.email=replay@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    config = repo / "ruff.toml"
    config.write_text('fix = true\n[lint]\nselect = ["F821"]\n', encoding="ascii")
    source = repo / "pricing.py"
    source.write_text("import unused\nprint(missing_shared)\nprint(missing_old)\n", encoding="ascii")
    target = commit("old catalog")
    source.write_text("import unused\n# prices\n\nprint(missing_shared)\nprint(missing_new)\n", encoding="ascii")
    candidate = commit("rejected catalog")
    refusal = run(sys.executable, "-I", "-m", "ruff", "check", ".")
    source.write_text("print('current catalog')\n", encoding="ascii")
    commit("replacement catalog")
    source.write_text("staged change\n", encoding="ascii")
    git("add", "pricing.py")
    source.write_text("unstaged change\n", encoding="ascii")

    def snapshot():
        return [git("rev-parse", "HEAD"), git("status", "--porcelain"), git("diff"), git("diff", "--cached"),
                git("worktree", "list", "--porcelain")]

    def replay(revision):
        receipt.write_text(json.dumps({"pass_id": "ruff-refusal", "promotion_result": {
            "target_before": target, "candidate_head": revision, "health_checks": [
                {"returncode": refusal.returncode, "command": ["uv", "run", "ruff", "check", "."],
                 "stdout_tail": refusal.stdout[-200:]},
            ],
        }}), encoding="utf-8")
        result = run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion", str(receipt))
        return result.returncode, json.loads(result.stdout)

    initial = snapshot()
    code, report = replay(candidate)
    unknown_code, unknown = replay("a" * len(candidate))
    findings = sorted((item["outcome"], *[
        [row["filename"], row["code"], row["location"]["row"], row["message"]] if row else None
        for row in (item["target"], item["candidate"])
    ]) for item in report.get("lint", {}).get("findings", []))
    old = ["pricing.py", "F821", 2, "Undefined name `missing_shared`"]
    expected = [("inherited", old, [*old[:2], 4, old[-1]]),
                ("introduced", None, ["pricing.py", "F821", 5, "Undefined name `missing_new`"]),
                ("resolved", ["pricing.py", "F821", 3, "Undefined name `missing_old`"], None)]
    preserved = snapshot() == initial
    passed = (refusal.returncode == 1 and code == 0 and report.get("ok") is True and findings == expected
              and report["target"]["commit"] == target and report["candidate"]["commit"] == candidate
              and unknown_code == 1 and unknown.get("ok") is False and preserved)
    return {"passed": passed, "observed": {"findings": findings, "original_exit": refusal.returncode,
            "replay_exit": code, "missing_commit_exit": unknown_code, "checkout_preserved": preserved}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="promotion-lint-") as directory:
        print(json.dumps(observe(Path(directory))))
