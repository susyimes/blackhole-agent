"""An unclassified PowerShell comparison preserves its native branch exit."""

import json
import sys
from pathlib import Path

from blackhole_agent.unbound import powershell_replay_argv, replay_validation_command


def observe(rejected_case=False):
    python = str(Path(sys.executable).resolve())
    comparison = "if (1 -eq 1) { exit 0 } else { exit 4 }"
    native = f'"{python}" -c "raise SystemExit(4)"'
    if rejected_case:
        traced = f'"{python}" -c "import sys; sys.stderr.write(\'traceback-marker\\n\'); raise SystemExit(1)"'
        cases = {
            "rejected": ("if (1 -eq 0) { exit 0 } else { exit 5 }", 5, True),
            "native": (native, 4, False),
            "traced": (traced, 1, False),
            "satisfied": (comparison, 0, True),
        }
    else:
        chain = (f'set BH_FALLBACK_MARK=1&& "{python}" -c "import os; '
                 "raise SystemExit(0 if os.environ.get('BH_FALLBACK_MARK')=='1' else 7)\"")
        cases = {"comparison": (comparison, 0, True), "native": (native, 4, False), "chain": (chain, 0, False)}
    observed = {"comparison_unclassified": powershell_replay_argv(comparison) is None}
    passed = observed["comparison_unclassified"] if not rejected_case else True
    for name, (command, code, fallback) in cases.items():
        row = replay_validation_command(Path("."), command, timeout=30)
        observed.update({f"{name}_exit": row["reproduced_exit_code"], f"{name}_ok": row["ok"],
                         f"{name}_fallback": row.get("shell_fallback")})
        passed &= (row["reproduced_exit_code"], row["ok"], bool(row.get("shell_fallback"))) == (code, code == 0, fallback)
    return passed, observed


def test_unclassified_comparison_falls_back_to_the_agent_shell():
    passed, observed = observe()
    assert passed, observed


def main(rejected_case=False):
    try:
        passed, observed = observe(rejected_case)
    except Exception as exc:  # noqa: BLE001 - unmet outcome must still exit 0
        passed, observed = False, {"error": type(exc).__name__, "detail": str(exc)[:500]}
    print(json.dumps({"passed": passed, "observed": observed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
