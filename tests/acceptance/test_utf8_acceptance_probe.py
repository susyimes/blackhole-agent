"""Replay the Hangul character that crashed the 2026-11-17 probe on a GBK pipe."""

import json
import subprocess
import tempfile
from pathlib import Path


def observe():
    from blackhole_agent.behavior_acceptance import replay_behavior_acceptance

    with tempfile.TemporaryDirectory(prefix="bh-utf8-probe-") as directory:
        root = Path(directory)
        (root / "src").mkdir()
        (root / "src/seed.py").write_text("VALUE = 1\n", encoding="ascii")
        probe = root / "tests/acceptance/probe.py"
        probe.parent.mkdir(parents=True)
        probe.write_text("import json\nprint(json.dumps({'passed': True, 'observed': '\\uD55C'}, ensure_ascii=False))",
                         encoding="ascii")
        git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgSign=false"]
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "seed"]):
            subprocess.run([*git, "-c", "core.hooksPath=.no-hooks", *args], cwd=root, check=True, capture_output=True, timeout=15)
        result = replay_behavior_acceptance(root, "HEAD", "tests/acceptance/probe.py", timeout=60)
    candidate = result.get("candidate", {})
    seen = {"exit_code": candidate.get("exit_code"), "hangul": "한" in candidate.get("stdout_tail", ""),
            "error": result.get("error", "")[-240:]}
    return seen["exit_code"] == 0 and seen["hangul"] and "probe crashed" not in seen["error"], seen


if __name__ == "__main__":
    try:
        passed, observed = observe()
    except Exception as error:
        passed, observed = False, {"error": str(error)}
    print(json.dumps({"passed": passed, "observed": observed}))
