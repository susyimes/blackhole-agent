"""Replay Unicode evidence and distinguish it from corrupt verdict bytes."""

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.acceptance_sweep import run_probe
from blackhole_agent.behavior_acceptance import replay_behavior_acceptance

EVIDENCE = "\ud55c\u0085\u2028\u2029\ufffd"
PROBE = """\
import json, sys
from seed import VALUE
line = json.dumps(dict(passed=VALUE == 2, observed=[VALUE, {evidence!a}]), ensure_ascii=False).encode('utf-8')
if {corrupt} and VALUE == 2:
    line = line.replace(b'\\xef\\xbf\\xbd', b'\\xff')
sys.stdout.buffer.write(b'log: \\xff\\r\\n' + line + b'\\r\\n \\r\\n')
"""


def exercise(root):
    seed = root / "src/seed.py"
    seed.parent.mkdir()
    seed.write_bytes(b"VALUE = 1\n")
    git = ["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
           "-c", "commit.gpgSign=false", "-c", "core.hooksPath=.no-hooks"]
    for args in (["init", "-q"], ["add", "src"], ["commit", "-qm", "seed"]):
        subprocess.run([*git, *args], cwd=root, check=True, capture_output=True, timeout=15)
    seed.write_bytes(b"VALUE = 2\n")
    probe = root / "tests/acceptance/fixture.py"
    probe.parent.mkdir(parents=True)
    observed = {}
    for label, evidence, corrupt in [("unicode", EVIDENCE, False), ("malformed", "\ufffd", True)]:
        probe.write_text(PROBE.format(evidence=evidence, corrupt=corrupt), encoding="utf-8")
        replay = replay_behavior_acceptance(root, "HEAD", probe.relative_to(root).as_posix())
        live = run_probe(probe)
        observed[label] = {
            "accepted": replay["ok"],
            "replay": [[row["status"], row["exit_code"], row.get("outcome", {}).get("observed")]
                       for row in (replay["baseline"], replay["candidate"])],
            "live": [live["status"], live["exit_code"], live["observed"]],
        }
    return observed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-verdict-") as directory:
        observed = exercise(Path(directory))
    passed = observed == {
        "unicode": {"accepted": True, "replay": [["unmet", 0, [1, EVIDENCE]], ["met", 0, [2, EVIDENCE]]],
                    "live": ["met", 0, [2, EVIDENCE]]},
        "malformed": {"accepted": False, "replay": [["unmet", 0, [1, "\ufffd"]], ["invalid", 0, None]],
                      "live": ["invalid", 0, None]},
    }
    print(json.dumps(dict(passed=passed, observed=observed)))
