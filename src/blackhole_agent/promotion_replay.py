"""Compare failed pytest and Ruff promotion checks at the recorded revisions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import contextmanager
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, BinaryIO

from blackhole_agent.process_capture import run_captured_process
from blackhole_agent.validation_env import sync_locked_environment


_SUMMARY_ROW = re.compile(r"(?P<kind>FAILED|ERROR) (?P<file>[^:]+\.py)(?P<case>::.+)?(?: - .*)?")


def _failed_tests(checks: list[dict]) -> list[tuple[str, str]]:
    """Read reported call failures, fixture errors and collection errors."""
    summaries = {}
    streams = (check.get(key) or "" for check in checks if check.get("returncode")
               for key in ("stdout_tail", "stderr_tail"))
    for stream in streams:
        in_summary = False
        for line in re.sub(r"\x1b\[[0-9;]*m", "", stream).splitlines():
            if line.startswith("==="):
                in_summary = bool(re.fullmatch(r"=+ short test summary info =+", line.strip()))
            if not in_summary or not (match := _SUMMARY_ROW.fullmatch(line)):
                continue
            file, case = match["file"].replace("\\", "/"), match["case"] or ""
            if file.startswith(("-", "@")) or "\0" in file or {"", ".", "..", ".git"}.intersection(file.lower().split("/")):
                continue
            phase = "call" if match["kind"] == "FAILED" else "fixture" if case else "collection"
            if phase != "call" or case:
                summaries[phase, file + case] = None
    return list(summaries)


def _git(cwd: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(["git", "-c", "core.longpaths=true", *args], cwd=cwd, env=env,
                   check=True, capture_output=True, timeout=120)


@contextmanager
def _checkout(repo: Path, revision: str, timeout: float):
    if not isinstance(revision, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise ValueError("missing full commit ID in promotion receipt")
    with tempfile.TemporaryDirectory(prefix="blackhole-promotion-") as directory:
        scratch = Path(directory).resolve()
        tree = scratch / "checkout"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON"))
               and k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"}}
        _git(repo, env, "clone", "--quiet", "--local", "--shared", "--no-checkout", "--no-tags", "--origin", "origin",
             "--single-branch", "--", str(repo), str(tree))
        _git(tree, env, "remote", "remove", "origin")
        _git(tree, env, "-c", f"core.hooksPath={scratch / 'no-hooks'}", "checkout", "--quiet", "--detach", revision)
        python = None
        if (tree / "uv.lock").is_file():
            python = sync_locked_environment(tree, scratch, env, timeout, options=("--all-extras",),
                                             purpose=f"locked promotion {revision[:12]}")
        yield tree, env, python


def _error_detail(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        return exc.stderr.decode("utf-8", "replace")[-1000:]
    return str(exc)


def _observe(repo: Path, revision: str, rows: list[str], timeout: float) -> dict[str, Any]:
    result = {"commit": revision, "cases": {}}
    try:
        with _checkout(repo, revision, timeout) as (tree, env, python):
            files = dict.fromkeys(row.partition("::")[0] for row in rows)
            available = [name for name in files if (tree / name).is_file() and (tree / name).resolve().is_relative_to(tree)]
            if not available:
                return {**result, "detail": "recorded test files absent at this revision"}
            env = dict(env, PYTHONPATH=os.pathsep.join(map(str, (tree / "src", tree))),
                       BLACKHOLE_DURABLE_ROOT=str(tree.parent / "state"))
            command = [str(python or sys.executable), "-I"]
            request = dict(rows=rows, files=available)
            if python is None:
                # Legacy receipts use installed tools, without editable .pth files.
                command.append("-S")
                request.update(prefix=sys.prefix, exec_prefix=sys.exec_prefix, libraries=list(dict.fromkeys([
                    sysconfig.get_path("purelib"), sysconfig.get_path("platlib"),
                    *(p for p in sys.path if Path(p).name in {"site-packages", "dist-packages"}),
                ])))
            output = tree.parent / "results.json"
            worker = Path(__file__).with_name("_promotion_pytest.py").resolve()
            process = run_captured_process([*command, str(worker), str(output)], input=json.dumps(request),
                                           cwd=tree, env=env, timeout=timeout, read_output=_output_tail)
            if output.is_file() and process.returncode in (0, 1, 5):
                return {**result, **json.loads(output.read_bytes()), "exit_code": process.returncode}
            detail = (process.stderr or process.stdout)[-1200:] or "pytest worker did not return observations"
            return {**result, "exit_code": process.returncode, "error": detail}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return {**result, "error": _error_detail(exc)}


def _observe_lint(tree: Path, env: dict, python: Path | None, timeout: float) -> list[dict]:
    env = {key: value for key, value in env.items() if not key.startswith("RUFF_")}
    env["XDG_CONFIG_HOME"] = env["APPDATA"] = str(tree.parent / "config")
    launcher = [sys.executable, "-I", "-m", "ruff"]
    if python is not None:
        executable = python.with_name("ruff.exe" if os.name == "nt" else "ruff")
        if not executable.is_file():
            raise ValueError("Ruff is missing from the locked promotion environment")
        launcher = [str(executable)]
    command = [*launcher, "check", ".", "--output-format=json", "--no-cache", "--no-fix-only", "--no-fix", "--no-show-fixes"]
    run = run_captured_process(command, cwd=tree, env=env, timeout=timeout, stdout_errors="strict")
    if run.returncode not in (0, 1) or not run.stdout.strip():
        raise ValueError((run.stderr or run.stdout)[-1200:].strip() or f"Ruff exited {run.returncode}")
    rows = json.loads(run.stdout)
    if not isinstance(rows, list) or bool(rows) != bool(run.returncode):
        raise ValueError("Ruff did not return a complete diagnostics list")
    for row in rows:
        row["filename"] = (tree / row["filename"]).resolve().relative_to(tree).as_posix()
    return rows


def _compare_lint(before: list[dict], after: list[dict], target: Path, candidate: Path) -> list[dict]:
    def key(row, start, end):
        return (row["filename"], row.get("cell"), row["code"], row["message"], start, end,
                row["location"]["column"], row["end_location"]["column"])

    old = {key(row, row["location"]["row"], row["end_location"]["row"]): row for row in before}
    line_maps = {}
    cases = []
    for row in after:
        name = row["filename"]
        cell = row.get("cell")
        if (name, cell) not in line_maps:
            left, right = (_source_lines(tree / name, cell) for tree in (target, candidate))
            line_maps[name, cell] = {
                b + offset: a + offset for a, b, size in SequenceMatcher(None, left, right).get_matching_blocks()
                for offset in range(1, size + 1)
            }
        lines = line_maps[name, cell]
        first, last = (row[field]["row"] for field in ("location", "end_location"))
        start = lines.get(first)
        same_span = start is not None and all(lines.get(line) == start + line - first for line in range(first, last + 1))
        match = old.pop(key(row, start, lines[last]), None) if same_span else None
        cases.append({"outcome": "inherited" if match else "introduced", "target": match, "candidate": row})
    cases.extend({"outcome": "resolved", "target": row, "candidate": None} for row in old.values())
    return cases


def _source_lines(path: Path, cell: int | None) -> list[bytes] | list[str]:
    source = path.read_bytes() if path.is_file() else b""
    if cell is None or not source:
        return source.splitlines()
    cells = json.loads(source)["cells"]
    return "".join(cells[cell - 1]["source"]).splitlines() if cell <= len(cells) else []


def _output_tail(stream: BinaryIO) -> str:
    stream.seek(max(0, stream.seek(0, os.SEEK_END) - 2000))
    return stream.read().decode("utf-8", "replace")


def _attribution(target: dict, candidate: dict) -> str:
    verified = {"passed", "failed"}
    if {target["status"], candidate["status"]} - verified or target.get("nodeid") != candidate.get("nodeid"):
        return "inconclusive"
    if candidate["status"] == "passed":
        return "not_reproduced"
    if target["status"] == "passed":
        return "introduced"
    return "inherited" if target["failure"] == candidate["failure"] else "changed_failure"


def _case_observation(run: dict, row: str, phase: str) -> dict:
    if row in run["cases"]:
        node, phases = run["cases"][row]
        observation = {"nodeid": node, "phase": phase, "status": "not_run", **phases.get(phase, {})}
        if phase == "teardown" and observation["status"] == "passed" and phases["setup"]["status"] != "passed":
            # Pytest runs teardown after broken setup, possibly with no fixture to clean up.
            observation["status"] = "incomplete_setup"
        return observation
    file, sep, _ = row.partition("::")
    context = {} if sep else {"phase": "collection", "nodeid": file}
    for path, detail in run.get("collection_errors", {}).items():
        if not path or file == path or file.startswith(path + "/"):
            return {**context, "status": "collection_error", "detail": detail}
    return {**context, "status": "unavailable" if "error" in run else "not_collected"}


def _compare_cases(rows: list[tuple[str, str]], target: dict, candidate: dict) -> list[dict]:
    compared = {}
    for kind, row in rows:
        phases = ("setup", "teardown") if kind == "fixture" else (kind,)
        checks = [(phase, _case_observation(target, row, phase), _case_observation(candidate, row, phase))
                  for phase in phases]
        if kind == "fixture":
            failures = [check for check in checks if any(item["status"] == "failed" for item in check[1:])]
            # Pytest summaries omit the fixture phase. When neither phase fails on replay,
            # report both so a skipped or unreachable phase cannot imply a fix.
            checks = failures or checks
        for phase, before, after in checks:
            old_node, new_node = before.get("nodeid"), after.get("nodeid")
            key = (phase, old_node, new_node) if old_node or new_node else (phase, row)
            compared.setdefault(key, {"reported": row, "phase": phase, "outcome": _attribution(before, after),
                                      "target": before, "candidate": after})
    return list(compared.values())


def replay_promotion(repo: Path, receipt: Path, *, timeout: float = 120) -> dict[str, Any]:
    """Compare observations in two private checkouts of the recorded commits."""
    repo = repo.resolve()
    try:
        record = json.loads(receipt.read_text(encoding="utf-8-sig"))
        promotion = record["promotion_result"]
        checks = promotion["health_checks"]
        target_id, candidate_id = (promotion.get(key) for key in ("target_before", "candidate_head"))
        pass_id = record.get("pass_id")
        failed = next((check for check in checks if check.get("returncode")), {})
        if failed.get("command") in (["ruff", "check", "."], ["uv", "run", "ruff", "check", "."]):
            with _checkout(repo, target_id, timeout) as old, _checkout(repo, candidate_id, timeout) as new:
                before, after = (_observe_lint(*snapshot, timeout) for snapshot in (old, new))
                return {"ok": True, "pass_id": pass_id, "target": {"commit": target_id},
                        "candidate": {"commit": candidate_id}, "cases": [],
                        "lint": {"findings": _compare_lint(before, after, old[0], new[0])}}
        rows = _failed_tests(checks)
        if not rows:
            raise ValueError("no named pytest failures or supported Ruff check in the pre-merge health summary")
        selections = list(dict.fromkeys(row for _, row in rows))
        target, candidate = (_observe(repo, revision, selections, timeout) for revision in (target_id, candidate_id))
        cases = _compare_cases(rows, target, candidate)
        del target["cases"], candidate["cases"]
        return {"ok": all(case["outcome"] != "inconclusive" for case in cases), "pass_id": pass_id,
                "target": target, "candidate": candidate, "cases": cases}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": _error_detail(exc), "cases": []}
