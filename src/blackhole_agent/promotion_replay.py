"""Compare failed promotion and Unbound validation checks at their recorded revisions."""

from __future__ import annotations

import json
import os
import re
import shlex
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
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CHECKOUT_TIMEOUT = 15 * 60


def _relative_test_file(name: str) -> bool:
    parts = name.lower().split("/")
    return (name.endswith(".py") and not name.startswith(("-", "@")) and ":" not in name and "\0" not in name
            and not {"", ".", "..", ".git"}.intersection(parts))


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
            if not _relative_test_file(file):
                continue
            phase = "call" if match["kind"] == "FAILED" else "fixture" if case else "collection"
            if phase != "call" or case:
                summaries[phase, file + case] = None
    return list(summaries)


def _git(cwd: Path, env: dict[str, str], *args: str, timeout: float = 120) -> str:
    result = run_captured_process(["git", "-c", "core.longpaths=true", *args], cwd=cwd, env=env, timeout=timeout)
    result.check_returncode()
    return result.stdout.strip()


@contextmanager
def _checkout(repo: Path, revision: str, timeout: float, *, candidate_tree: str | None = None):
    if not isinstance(revision, str) or not _OBJECT_ID.fullmatch(revision):
        raise ValueError("missing full commit ID in promotion receipt")
    with tempfile.TemporaryDirectory(prefix="blackhole-promotion-") as directory:
        scratch = Path(directory).resolve()
        tree = scratch / "checkout"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON"))
               and k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"}}
        _git(repo, env, "clone", "--quiet", "--local", "--shared", "--no-checkout", "--no-tags", "--origin", "origin",
             "--single-branch", "--", str(repo), str(tree))
        _git(tree, env, "remote", "remove", "origin")
        checkout = revision
        if candidate_tree is not None:
            if _git(tree, env, "cat-file", "-t", candidate_tree) != "tree":
                raise ValueError("missing candidate tree in validation receipt")
            checkout = _git(tree, env, "-c", "user.name=Replay", "-c", "user.email=replay@example.invalid",
                            "-c", "commit.gpgSign=false", "commit-tree", candidate_tree, "-p", revision,
                            "-m", "Temporary validation replay")
        _git(tree, env, "-c", f"core.hooksPath={scratch / 'no-hooks'}",
             "-c", f"checkout.workers={min(4, os.cpu_count() or 1)}", "checkout", "--quiet", "--detach", checkout,
             timeout=_CHECKOUT_TIMEOUT)
        python = None
        if (tree / "uv.lock").is_file():
            python = sync_locked_environment(tree, scratch, env, timeout, options=("--all-extras",),
                                             purpose=f"locked promotion {revision[:12]}")
        yield tree, env, python


def _error_detail(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        detail = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else exc.stderr
        return detail[-1000:]
    return str(exc)


def retain_rejected_pytest_snapshot(repo: Path, acceptance: dict, replays: list[dict]) -> None:
    """Keep both recorded snapshots reachable without moving the mission branch."""
    baseline, tree = (acceptance.get(key, "") for key in ("baseline_commit", "candidate_tree"))
    has_snapshots = all(isinstance(oid, str) and _OBJECT_ID.fullmatch(oid) for oid in (baseline, tree))
    if not has_snapshots or not any(_failed_pytest_files(row) for row in replays):
        return
    namespace = "refs/blackhole-agent/rejected"
    refs = {f"{namespace}/baselines/{baseline}": baseline, f"{namespace}/trees/{tree}": tree}
    updates = "".join(f"update {ref} {oid}\n" for ref, oid in refs.items())
    try:
        result = run_captured_process(["git", "update-ref", "--no-deref", "--stdin"], cwd=repo,
                                      input=updates.encode("ascii"), timeout=30)
        result.check_returncode()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        acceptance["retention_error"] = _error_detail(error)
    else:
        acceptance["retained_refs"] = refs


def _observe(repo: Path, revision: str, rows: list[str], timeout: float, *,
             context: list[str] | None = None, candidate_tree: str | None = None) -> dict[str, Any]:
    result = {"tree": candidate_tree, "cases": {}} if candidate_tree else {"commit": revision, "cases": {}}
    try:
        with _checkout(repo, revision, timeout, candidate_tree=candidate_tree) as (tree, env, python):
            files = context if context is not None else list(dict.fromkeys(row.partition("::")[0] for row in rows))
            available = [name for name in files if (tree / name).is_file() and (tree / name).resolve().is_relative_to(tree)]
            if context is not None and available != files:
                raise ValueError("an original pytest file is unavailable at this revision")
            if not available:
                return {**result, "detail": "recorded test files absent at this revision"}
            env = dict(env, PYTHONPATH=os.pathsep.join(map(str, (tree / "src", tree))),
                       BLACKHOLE_DURABLE_ROOT=str(tree.parent / "state"))
            command = [str(python or sys.executable), "-I"]
            request = dict(rows=rows, files=available, contextual=context is not None)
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
            if output.is_file():
                observed = json.loads(output.read_bytes())
                if process.returncode in (0, 1, 5) or (process.returncode == 2 and observed.get("collection_errors")):
                    return {**result, **observed, "exit_code": process.returncode}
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


def _pytest_files(command: str) -> list[str]:
    """Interpret the recorded file selection as data, with no shell or pytest options from the receipt."""
    if re.search(r"[\x00\r\n;&|<>^%$`*?]", command):
        return []
    try:
        args = shlex.split(command.replace("\\", "/"))
    except ValueError:
        return []
    if not args or not re.fullmatch(r"(?:\./)?(?:\.venv/(?:Scripts|bin)/)?python(?:\.exe)?", args[0], re.I):
        return []
    if args[1:3] != ["-m", "pytest"]:
        return []
    files = args[3:]
    if files[:1] == ["-q"]:
        files = files[1:]
    if files[:1] == ["--"]:
        files = files[1:]
    return files if all(map(_relative_test_file, files)) else []


def _unbound_context(record: dict) -> tuple[Any, str, list[str], list[dict]]:
    gate = record["milestone_gate"]
    if gate.get("accepted") is not False or not gate.get("requested"):
        raise ValueError("expected a rejected Unbound milestone receipt")
    replays = gate["validation_replay"]
    snapshot = next((row for row in replays if row.get("command") == "controller:behavior-acceptance"), {})
    revision, tree = snapshot.get("baseline_commit"), snapshot.get("candidate_tree")
    if not revision or not isinstance(tree, str) or not _OBJECT_ID.fullmatch(tree):
        raise ValueError("receipt has no recorded baseline commit and candidate tree")
    for row in replays:
        if files := _failed_pytest_files(row):
            return revision, tree, files, [{**row, "returncode": row["reproduced_exit_code"]}]
    raise ValueError("no failed standalone 'python -m pytest [-q] FILE...' replay in receipt")


def _failed_pytest_files(row: dict) -> list[str]:
    command = row.get("command")
    if row.get("reproduced_exit_code") in (1, 2) and isinstance(command, str):
        return _pytest_files(command)
    return []


def replay_promotion(repo: Path, receipt: Path, *, timeout: float = 120) -> dict[str, Any]:
    """Compare observations in two private checkouts of the recorded snapshots."""
    repo = repo.resolve()
    try:
        record = json.loads(receipt.read_text(encoding="utf-8-sig"))
        context = candidate_tree = None
        if "milestone_gate" in record:
            target_id, candidate_tree, context, checks = _unbound_context(record)
            candidate_id = target_id
        else:
            promotion = record["promotion_result"]
            checks = promotion["health_checks"]
            target_id, candidate_id = (promotion.get(key) for key in ("target_before", "candidate_head"))
        identity = {"files": context} if context else {"pass_id": record.get("pass_id")}
        failed = next((check for check in checks if check.get("returncode")), {})
        if failed.get("command") in (["ruff", "check", "."], ["uv", "run", "ruff", "check", "."]):
            with _checkout(repo, target_id, timeout) as old, _checkout(repo, candidate_id, timeout) as new:
                before, after = (_observe_lint(*snapshot, timeout) for snapshot in (old, new))
                return {"ok": True, **identity, "target": {"commit": target_id},
                        "candidate": {"commit": candidate_id}, "cases": [],
                        "lint": {"findings": _compare_lint(before, after, old[0], new[0])}}
        original = {}
        for report in failed.get("pytest_failures") or ():
            phase, node = report["phase"], report["nodeid"]
            file = node.partition("::")[0]
            if phase in {"setup", "call", "teardown", "collection"} and file in (context or ()):
                original.setdefault((phase, file if phase == "collection" else node), report)
        rows, candidate = list(original) or _failed_tests(checks), None
        if not rows and context is not None:
            # A quiet or truncated receipt may never have named the original failures.
            # Run the candidate shard once and use its structured phase reports as selectors.
            candidate = _observe(repo, candidate_id, [], timeout, context=context, candidate_tree=candidate_tree)
            rows = [(phase, node) for node, (_, phases) in candidate["cases"].items()
                    for phase, observation in phases.items() if observation["status"] == "failed"]
            if not rows:
                return {"ok": False, **identity, "cases": [], "candidate": candidate,
                        "error": candidate.get("error") or "no named pytest failures reproduced in the recorded shard"}
        elif not rows:
            raise ValueError("no named pytest failures or supported Ruff check in the recorded summary")
        selections = list(dict.fromkeys(row for _, row in rows))
        target = _observe(repo, target_id, selections, timeout, context=context)
        if candidate is None:
            candidate = _observe(repo, candidate_id, selections, timeout, context=context, candidate_tree=candidate_tree)
        cases = _compare_cases(rows, target, candidate)
        for case in cases:
            occurrence = original.get((case["phase"], case["reported"]))
            if occurrence is not None:
                case["original"] = occurrence
        del target["cases"], candidate["cases"]
        return {"ok": all(case["outcome"] != "inconclusive" for case in cases), **identity,
                "target": target, "candidate": candidate, "cases": cases}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": _error_detail(exc), "cases": []}
