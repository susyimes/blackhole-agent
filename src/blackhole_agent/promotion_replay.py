"""Re-run the named pytest failures from a supervisor's pre-merge health check."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from blackhole_agent.process_capture import run_captured_process


_SUMMARY_ROW = re.compile(r"(?P<kind>FAILED|ERROR) (?P<file>[^:]+\.py)(?P<case>::.+)?(?: - .*)?")


def _failed_tests(checks: list[dict]) -> list[str]:
    """Select failed test calls and module collection errors from pytest's short summary."""
    summaries = []
    for check in checks:
        if not check.get("returncode"):
            continue
        for stream in ("stdout_tail", "stderr_tail"):
            output = re.sub(r"\x1b\[[0-9;]*m", "", check.get(stream) or "")
            in_summary = False
            for line in output.splitlines():
                if line.startswith("==="):
                    in_summary = bool(re.fullmatch(r"=+ short test summary info =+", line.strip()))
                if not in_summary or not (match := _SUMMARY_ROW.fullmatch(line)):
                    continue
                file, case = match["file"].replace("\\", "/"), match["case"] or ""
                if (match["kind"] == "FAILED") != bool(case):
                    continue  # A named setup or teardown ERROR is not a module collection failure.
                if (not file.startswith(("-", "@")) and ":" not in file and "\0" not in file
                        and not {"", ".", "..", ".git"}.intersection(file.lower().split("/"))):
                    summaries.append(file + case)
    return list(dict.fromkeys(summaries))


def _git(cwd: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(["git", "-c", "core.longpaths=true", *args], cwd=cwd, env=env,
                   check=True, capture_output=True, timeout=120)


def _observe(repo: Path, revision: str, rows: list[str], scratch: Path, timeout: float) -> dict[str, Any]:
    result = {"commit": revision, "cases": {}}
    try:
        if not isinstance(revision, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
            raise ValueError("missing full commit ID in promotion receipt")
        tree = scratch / "checkout"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON"))
               and k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"}}
        _git(repo, env, "clone", "--quiet", "--local", "--shared", "--no-checkout", "--no-tags", "--origin", "origin",
             "--single-branch", "--", str(repo), str(tree))
        _git(tree, env, "remote", "remove", "origin")
        _git(tree, env, "-c", f"core.hooksPath={scratch / 'no-hooks'}", "checkout", "--quiet", "--detach", revision)
        files = dict.fromkeys(row.partition("::")[0] for row in rows)
        available = [name for name in files if (tree / name).is_file() and (tree / name).resolve().is_relative_to(tree)]
        if not available:
            return {**result, "detail": "recorded test files absent at this revision"}
        env.update(PYTHONPATH=os.pathsep.join(map(str, (tree / "src", tree))),
                   BLACKHOLE_DURABLE_ROOT=str(scratch / "state"))
        # -S excludes editable-install .pth files pointing back at the operator's checkout.
        libraries = list(dict.fromkeys([sysconfig.get_path("purelib"), sysconfig.get_path("platlib"),
                                        *(p for p in sys.path if Path(p).name in {"site-packages", "dist-packages"})]))
        selection = scratch / "selection.json"
        selection.write_text(json.dumps({"rows": rows, "files": available, "libraries": libraries,
                                         "prefix": sys.prefix, "exec_prefix": sys.exec_prefix}), encoding="ascii")
        worker = Path(__file__).with_name("_promotion_pytest.py").resolve()
        command = [sys.executable, "-I", "-S", str(worker), str(selection)]
        process = run_captured_process(command, cwd=tree, env=env, timeout=timeout, read_output=_output_tail)
        output = scratch / "results.json"
        if output.is_file() and process.returncode in (0, 1, 5):
            return {**result, **json.loads(output.read_bytes()), "exit_code": process.returncode}
        detail = (process.stderr or process.stdout)[-1200:] or "pytest worker did not return observations"
        return {**result, "exit_code": process.returncode, "error": detail}
    except subprocess.CalledProcessError as exc:
        return {**result, "error": (exc.stderr or b"").decode("utf-8", "replace")[-1000:] or str(exc)}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**result, "error": str(exc)}


def _output_tail(stream: BinaryIO) -> str:
    stream.seek(max(0, stream.seek(0, os.SEEK_END) - 2000))
    return stream.read().decode("utf-8", "replace")


def _attribution(target: dict, candidate: dict) -> str:
    if target["status"] not in {"passed", "failed"} or target.get("nodeid") != candidate.get("nodeid"):
        return "inconclusive"
    if candidate["status"] == "passed":
        return "not_reproduced"
    if candidate["status"] == "failed":
        if target["status"] == "passed":
            return "introduced"
        return "inherited" if target["failure"] == candidate["failure"] else "changed_failure"
    return "inconclusive"


def _case_observation(run: dict, row: str) -> dict:
    if row in run["cases"]:
        return run["cases"][row]
    file, sep, _ = row.partition("::")
    context = {} if sep else {"phase": "collection", "nodeid": file}
    for path, detail in run.get("collection_errors", {}).items():
        if not path or file == path or file.startswith(path + "/"):
            return {**context, "status": "collection_error", "detail": detail}
    return {**context, "status": "unavailable" if "error" in run else "not_collected"}


def replay_promotion(repo: Path, receipt: Path, *, timeout: float = 120) -> dict[str, Any]:
    """Compare pytest observations in two private checkouts of the recorded commits."""
    repo = repo.resolve()
    try:
        record = json.loads(receipt.read_text(encoding="utf-8-sig"))
        promotion = record["promotion_result"]
        rows = _failed_tests(promotion["health_checks"])
        if not rows:
            raise ValueError("no named pytest failures in the pre-merge health summary")
        def replay(key):
            with tempfile.TemporaryDirectory(prefix="blackhole-promotion-") as directory:
                return _observe(repo, promotion.get(key), rows, Path(directory).resolve(), timeout)

        target, candidate = replay("target_before"), replay("candidate_head")
        cases = []
        for row in rows:
            before = _case_observation(target, row)
            after = _case_observation(candidate, row)
            cases.append({"reported": row, "outcome": _attribution(before, after), "target": before, "candidate": after})
        return {"ok": all(case["outcome"] != "inconclusive" for case in cases), "pass_id": record.get("pass_id"),
                "target": {k: v for k, v in target.items() if k != "cases"},
                "candidate": {k: v for k, v in candidate.items() if k != "cases"}, "cases": cases}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"ok": False, "error": str(exc), "cases": []}
