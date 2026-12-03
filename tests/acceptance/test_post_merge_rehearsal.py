# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Rehearse two real supervisor rollbacks after their candidate worktrees have been retired."""

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from blackhole_agent import github_growth, suite_shards
from blackhole_agent.supervisor import SupervisorConfig, promote_candidate


def observe(root):
    helper = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"](root)
    trace = root / "invoice-builds"
    fixture.write(".gitignore", "rate.cache\nbusy\ninvoice.py\n__pycache__/\n.venv/\n")
    fixture.write("pytest.ini", "[pytest]\ntestpaths = checks\n")
    fixture.write("ignored/test_example.py", "def test_example(): assert False\n")
    fixture.write("checks/test_invoice.py", f"""from pathlib import Path
def test_build_invoice():
    rate = Path("rate").read_text()
    with Path({str(trace)!r}).open("a") as stream:
        print(rate, file=stream)
    assert not Path("busy").exists(), "invoice database busy"
    source = Path("rate.cache").read_text() if Path("rate.cache").exists() else rate
    Path("invoice.py").write_text("total = " + source + "\\n")
""")
    rate = fixture.write("rate", "7")
    target = fixture.commit("published invoice rate")
    branch = fixture.git("branch", "--show-current")
    commands = ("pytest -q", "ruff check --no-cache --select F821 invoice.py", "pytest -q")
    config = SupervisorConfig(repo_path=fixture.repo, output_dir=root / "supervisor", target_branch=branch,
                              push_promotions=False, health_commands=commands)
    fixture.write("busy", "local database in use")
    sentinel = fixture.write(".venv/owner", "live environment")
    records = {}
    for name, value in (("healthy", "9"), ("broken", "missing_rate")):
        work = root / name
        fixture.git("worktree", "add", "-qb", name, str(work), target)
        point = github_growth.create_rollback_point(repo_path=work, status_porcelain="")
        github_growth.write_rollback_point(config.resolved_growth_output_dir, point)
        (work / "rate").write_text(value)
        fixture.git("-C", str(work), "commit", "-qam", name)
        (work / "rate.cache").write_text("9")
        head = fixture.git("-C", str(work), "rev-parse", "HEAD")
        result = promote_candidate(config, candidate_repo_path=work, pass_id=name, candidate_branch=name,
                                   candidate_head=head)
        if not result.rollback_succeeded or result.target_after != target:
            return {"passed": False, "observed": {"fixture": name, "promotion": asdict(result)}}
        records[name] = asdict(result)
        fixture.git("worktree", "remove", "--force", str(work))

    fixture.write("rate", "42")
    fixture.commit("operator moved on")
    dirty = fixture.dirty(rate)
    observations = {}

    def replay(record):
        receipt = json.dumps({"pass_id": "invoice", "promotion_result": record}).encode()
        fixture.receipt.write_bytes(receipt)
        trace.write_bytes(b"")
        code, report = fixture.diagnose()
        intact = fixture.receipt.read_bytes() == receipt and fixture.state() == dirty
        return code, report, trace.read_text().splitlines(), intact

    passed = True
    for name, record in records.items():
        code, report, visits, intact = replay(record)
        checks = report.get("checks", [])
        exits = {key: [row[key]["exit_code"] for row in checks] for key in ("recorded", "target", "candidate")}
        lint = checks[1]["candidate"].get("stdout_tail", "") if len(checks) > 1 else ""
        diagnostic = "F821" in lint and "missing_rate" in lint
        broken = name == "broken"
        expected_visits = ["7", "7", "missing_rate"] if broken else ["7", "7", "9", "9"]
        passed &= (intact and report.get("phase") == "post_merge" and report.get("ok") is (not broken)
                   and code == int(broken) and visits == expected_visits
                   and report["target"]["commit"] == target and report["candidate"]["commit"] == record["candidate_head"]
                   and [row["command"] for row in checks] == [row["command"] for row in record["health_checks"]]
                   and exits == {"recorded": [1, None, None], "target": [0, 0, 0],
                                 "candidate": [0, 1, None] if broken else [0, 0, 0]}
                   and diagnostic is broken)
        observations[name] = dict(exit=code, exits=exits, invoice_builds=visits, lint_diagnostic=diagnostic,
                                  error=report.get("error"), intact=intact)
    record = records["healthy"]
    for name, command in (("mismatched_prefix", ["uv", "run", "pytest"]), ("unsupported_tail", ["git", "status"])):
        field = "post_merge_health_checks" if name == "mismatched_prefix" else "health_checks"
        checks = [dict(row) for row in record[field]]
        checks[-1]["command"] = command
        code, report, visits, intact = replay({**record, field: checks})
        observations[name] = dict(exit=code, error=report.get("error"), invoice_builds=visits)
        passed &= code == 1 and bool(report.get("error")) and not visits and intact
    return {"passed": passed and sentinel.read_text() == "live environment", "observed": observations}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-rollback-") as directory, patch.dict(os.environ, {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }):
        try:
            result = observe(Path(directory).resolve())
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            result = {"passed": False, "observed": {"error": str(exc)}}
        print(json.dumps(result))
