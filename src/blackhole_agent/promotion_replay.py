"""Compare failed promotion and Unbound validation checks at their recorded revisions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Any, Callable, TypeVar

from blackhole_agent.file_guard import replace_file
from blackhole_agent.process_capture import run_captured_process
from blackhole_agent.suite_inputs import file_digest
from blackhole_agent.suite_shards import stalled_pytest_case
from blackhole_agent.validation_env import diagnostic_tail, run_python_observer, sync_locked_environment


_SUMMARY_ROW = re.compile(r"(?P<kind>FAILED|ERROR) (?P<file>[^:]+\.py)(?P<case>::.+)?(?: - .*)?")
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Identify a failed launcher even when its selectors cannot be interpreted.
_PYTEST_LAUNCH = re.compile(
    r"""^\s*(?:uv\s+run\s+(?:(?:--locked|--frozen|--offline|--(?:extra|group)\s+\S+)\s+)*)?"""
    r"""(?:(?:"[^"]+"|'[^']+'|\S+)\s+-m\s+)?["']?(?:[^"'\s]+[/\\])?pytest(?:\.exe)?["']?(?=\s|$)""", re.I)
_CHECKOUT_TIMEOUT = 15 * 60
_BUNDLE_REF = "refs/blackhole-agent/replay/v1"
_Item = TypeVar("_Item", str, int)


def _project_path(name: str) -> bool:
    return (not name.startswith(("-", "@", "~")) and ":" not in name and "\0" not in name
            and not {"", ".", "..", ".git"}.intersection(name.lower().split("/")))


def _relative_test_file(name: str) -> bool:
    return name.endswith(".py") and _project_path(name)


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


@contextmanager
def _replay_clone(repo: Path, deadline: float):
    with tempfile.TemporaryDirectory(prefix="blackhole-promotion-") as directory:
        scratch = Path(directory).resolve()
        tree = scratch / "checkout"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON"))
               and k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"}}

        def git(*args, cwd=tree, timeout=120, input=None):
            result = run_captured_process(["git", "-c", "core.longpaths=true", *args], cwd=cwd, env=env,
                                          timeout=min(timeout, deadline - time.monotonic()), input=input)
            result.check_returncode()
            return result.stdout.strip()

        git("clone", "--quiet", "--local", "--shared", "--no-checkout", "--no-tags", "--origin", "origin",
            "--single-branch", "--", str(repo), str(tree), cwd=repo)
        git("remote", "remove", "origin")
        yield tree, env, git


def _replay_commit(git, tree: str, parent: str) -> str:
    return git("-c", "user.name=Replay", "-c", "user.email=replay@example.invalid", "-c", "commit.gpgSign=false",
               "commit-tree", tree, "-p", parent, "-m", "Temporary validation replay")


@contextmanager
def _checkout(repo: Path, revision: str, timeout: float, *, candidate_tree: str | None = None,
              deadline: float = float("inf")):
    if not isinstance(revision, str) or not _OBJECT_ID.fullmatch(revision):
        raise ValueError("missing full commit ID in promotion receipt")
    with _replay_clone(repo, deadline) as (tree, env, git):
        scratch = tree.parent
        checkout = revision
        if candidate_tree is not None:
            if git("cat-file", "-t", candidate_tree) != "tree":
                raise ValueError("missing candidate tree in validation receipt")
            checkout = _replay_commit(git, candidate_tree, revision)
        git("-c", f"core.hooksPath={scratch / 'no-hooks'}", "-c", f"checkout.workers={min(4, os.cpu_count() or 1)}",
            "checkout", "--quiet", "--detach", checkout, timeout=_CHECKOUT_TIMEOUT)
        python = None
        if (tree / "uv.lock").is_file():
            python = sync_locked_environment(tree, scratch, env, min(timeout, deadline - time.monotonic()),
                                             options=("--all-extras",),
                                             purpose=f"locked promotion {revision[:12]}")
        yield tree, env, python


def _error_detail(exc: BaseException) -> str:
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        detail = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else exc.stderr
        return detail[-1000:]
    return str(exc)


def retain_rejected_snapshot(
    repo: Path, acceptance: dict, replays: list[dict], *, probe_source: bytes | None = None,
) -> None:
    """Pin the snapshots and, for a rejected behavior check, the exact bytes that ran."""
    baseline, tree = (acceptance.get(key, "") for key in ("baseline_commit", "candidate_tree"))
    has_snapshots = all(isinstance(oid, str) and _OBJECT_ID.fullmatch(oid) for oid in (baseline, tree))
    if not has_snapshots:
        return
    if probe_source is None and "probe_blob" not in acceptance and not any(
        _failed_pytest_selection(row) or _deferred_selection(row) for row in replays
    ):
        return
    namespace = "refs/blackhole-agent/rejected"
    refs = {f"{namespace}/baselines/{baseline}": baseline, f"{namespace}/trees/{tree}": tree}
    try:
        if probe_source is not None:
            blob = subprocess.check_output(["git", "hash-object", "-w", "--stdin", "--no-filters"], cwd=repo,
                                           input=probe_source, stderr=subprocess.PIPE, timeout=30).decode("ascii").strip()
            acceptance["probe_blob"] = blob
        if blob := acceptance.get("probe_blob"):
            if not isinstance(blob, str) or not _OBJECT_ID.fullmatch(blob):
                raise ValueError("invalid archived acceptance probe blob")
            refs[f"{namespace}/probes/{blob}"] = blob
        updates = "".join(f"update {ref} {oid}\n" for ref, oid in refs.items())
        result = run_captured_process(["git", "update-ref", "--no-deref", "--stdin"], cwd=repo,
                                      input=updates.encode("ascii"), timeout=30)
        result.check_returncode()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        acceptance["retention_error"] = _error_detail(error)
    else:
        acceptance["retained_refs"] = refs
        if "probe_blob" in acceptance:
            acceptance.pop("retention_error", None)


retain_rejected_pytest_snapshot = retain_rejected_snapshot


def _run_pytest(tree: Path, env: dict, python: Path | None, timeout: float, request: dict):
    state = tree.parent / "state"
    state.mkdir(exist_ok=True)
    env = dict(env, PYTHONPATH=os.pathsep.join(map(str, (tree / "src", tree))),
               BLACKHOLE_DURABLE_ROOT=str(state))
    return run_python_observer(Path(__file__).with_name("_promotion_pytest.py"), tree.parent / "results.json",
                               request, cwd=tree, python=python, env=env, timeout=timeout)


def _observe(repo: Path, revision: str, rows: list[str], timeout: float, *,
             context: _CheckSelection | None = None, candidate_tree: str | None = None,
             deadline: float = float("inf"), watch_timeout: bool = False,
             identify_tests: bool = False, test_order: list[str] | None = None,
             predecessors: tuple[_CheckSelection, ...] = ()) -> dict[str, Any]:
    result = {"tree": candidate_tree, "cases": {}} if candidate_tree else {"commit": revision, "cases": {}}
    try:
        with _checkout(repo, revision, timeout, candidate_tree=candidate_tree, deadline=deadline) as (tree, env, python):
            for selection in predecessors:
                process = _run_recorded_check(tree, env, python, min(timeout, deadline - time.monotonic()), selection)
                if process.returncode:
                    raise ValueError(f"preceding {selection.tool} check exited {process.returncode} during replay")
            files = context.files if context else list(dict.fromkeys(row.partition("::")[0] for row in rows))
            available = [name for name in files if (tree / name).is_file() and (tree / name).resolve().is_relative_to(tree)]
            if context is not None and available != files:
                raise ValueError("an original pytest file is unavailable at this revision")
            if not available:
                return {**result, "detail": "recorded test files absent at this revision"}
            if identify_tests:
                result["test_files"] = {name: file_digest(tree / name).hex() for name in available}
            request = dict(rows=rows, targets=context.targets if context else available,
                           filters=context.filters if context else (), contextual=context is not None,
                           watch_timeout=watch_timeout, test_order=test_order)
            output = tree.parent / "results.json"
            output.unlink(missing_ok=True)
            try:
                process = _run_pytest(tree, env, python, min(timeout, deadline - time.monotonic()), request)
            except subprocess.TimeoutExpired as exc:
                return {**result, "error": f"pytest timed out after {exc.timeout:g} seconds", "timed_out": True,
                        "active": stalled_pytest_case(tree.parent)}
            if output.is_file():
                observed = json.loads(output.read_bytes())
                if process.returncode in (0, 1, 5) or (process.returncode == 2 and observed.get("collection_errors")):
                    return {**result, **observed, "exit_code": process.returncode}
            detail = (process.stderr or process.stdout)[-1200:] or "pytest worker did not return observations"
            return {**result, "exit_code": process.returncode, "error": detail}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return {**result, "error": _error_detail(exc)}


def _run_ruff(tree: Path, env: dict, python: Path | None, timeout: float, args: list[str], **capture):
    env = {key: value for key, value in env.items() if not key.startswith("RUFF_")}
    env["XDG_CONFIG_HOME"] = env["APPDATA"] = str(tree.parent / "config")
    launcher = [sys.executable, "-I", "-m", "ruff"]
    if python is not None:
        executable = python.with_name("ruff.exe" if os.name == "nt" else "ruff")
        if not executable.is_file():
            raise ValueError("Ruff is missing from the locked promotion environment")
        launcher = [str(executable)]
    return run_captured_process([*launcher, "check", *args], cwd=tree, env=env, timeout=timeout, **capture)


def _ruff_args(selection: _CheckSelection, *mode: str) -> list[str]:
    filters = [arg for arg in selection.filters if arg not in {"--no-cache", "--no-fix"}]
    return [*filters, "--no-cache", "--no-fix-only", *mode, "--", *selection.targets]


def _observe_lint(tree: Path, env: dict, python: Path | None, timeout: float,
                  selection: _CheckSelection | None = None) -> list[dict]:
    selection = selection or _CheckSelection("ruff", (".",), ())
    selection.check_paths(tree)
    args = _ruff_args(selection, "--no-fix", "--no-show-fixes", "--output-format=json")
    run = _run_ruff(tree, env, python, timeout, args, stdout_errors="strict")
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


def _attribution(target: dict, candidate: dict, *, archived_timeout: bool = False) -> str:
    if archived_timeout:
        return {
            ("passed", "timed_out"): "introduced_timeout",
            ("timed_out", "timed_out"): "inherited_timeout",
            ("passed", "passed"): "not_reproduced",
            ("timed_out", "passed"): "not_reproduced",
        }.get((target["status"], candidate["status"]), "inconclusive")
    verified = {"passed", "failed"}
    if {target["status"], candidate["status"]} - verified or target.get("nodeid") != candidate.get("nodeid"):
        return "inconclusive"
    if candidate["status"] == "passed":
        return "not_reproduced"
    if target["status"] == "passed":
        return "introduced"
    return "inherited" if target["failure"] == candidate["failure"] else "changed_failure"


def _case_observation(run: dict, row: str, phase: str) -> dict:
    active = {"nodeid": row, "phase": phase}
    if run.get("timed_out") and run.get("active") == active:
        return {**active, "status": "timed_out"}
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


def _compare_cases(
    rows: list[tuple[str, str]], before_run: dict, after_run: dict, original: dict, *,
    archived_timeout: bool = False, verify_repair: bool = False,
) -> list[dict]:
    roles = ("rejected", "repair") if verify_repair else ("target", "candidate")
    compared = {}
    for kind, row in rows:
        phases = ("setup", "teardown") if kind == "fixture" else (kind,)
        checks = [(phase, _case_observation(before_run, row, phase), _case_observation(after_run, row, phase))
                  for phase in phases]
        if kind == "fixture":
            failures = [check for check in checks if any(item["status"] == "failed" for item in check[1:])]
            # Pytest summaries omit the fixture phase. When neither phase fails on replay,
            # report both so a skipped or unreachable phase cannot imply a fix.
            checks = failures or checks
        for phase, before, after in checks:
            old_node, new_node = before.get("nodeid"), after.get("nodeid")
            key = (phase, old_node, new_node) if old_node or new_node else (phase, row)
            first, second = (after, before) if verify_repair else (before, after)
            outcome = _attribution(first, second, archived_timeout=archived_timeout)
            if verify_repair:
                ran_test = "::" not in row or _case_observation(after_run, row, "call")["status"] == "passed"
                if outcome in {"introduced", "introduced_timeout"} and ran_test:
                    outcome = "repaired"
                elif outcome != "not_reproduced":
                    outcome = "unverified"
            case = {"reported": row, "phase": phase, "outcome": outcome, roles[0]: before, roles[1]: after}
            if occurrence := original.get((phase, row)):
                case["original"] = occurrence
            compared.setdefault(key, case)
    return list(compared.values())


@dataclass(frozen=True)
class _CheckSelection:
    tool: str
    targets: tuple[str, ...]
    filters: tuple[str, ...]

    @property
    def files(self) -> list[str]:
        return list(dict.fromkeys(target.partition("::")[0] for target in self.targets))

    def check_paths(self, tree: Path) -> None:
        if any(not (tree / name).resolve().is_relative_to(tree) for name in self.files):
            raise ValueError("recorded path resolves outside the candidate checkout")


def _recorded_selection(command: str) -> _CheckSelection | None:
    """Read literal project paths and supported tool options without invoking a shell."""
    if not isinstance(command, str) or re.search(r"[\x00\r\n;&|<>^%$`*?]", command):
        return None
    try:
        lexer = shlex.shlex(command, posix=True)
        lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", ""
        args = list(lexer)
    except ValueError:
        return None
    return _tool_selection(args)


def _tool_selection(args: list[str], *, discovery: bool = False) -> _CheckSelection | None:
    """Interpret an argv vector. Supervisor checks may rely on configured pytest discovery."""
    if not isinstance(args, list) or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in args):
        return None
    if args[:2] == ["uv", "run"]:
        args = args[2:]
    if args[1:2] == ["-m"] and re.fullmatch(
        r"(?:\./)?(?:\.venv/(?:Scripts|bin)/)?python(?:\.exe)?", args[0].replace("\\", "/"), re.I,
    ):
        args = args[2:]
    if args[:2] == ["ruff", "check"]:
        tool, tokens = "ruff", iter(args[2:])
    elif args[:1] == ["pytest"]:
        tool, tokens = "pytest", iter(args[1:])
    else:
        return None
    targets, filters = [], []
    options = True
    for token in tokens:
        if options and token == "--":
            options = False
            continue
        if options and token.startswith("-"):
            if tool == "ruff":
                option, equals, value = token.partition("=")
                if token in {"--no-cache", "--no-fix"}:
                    filters.append(token)
                    continue
                if option not in {"--select", "--ignore", "--extend-select", "--extend-ignore"}:
                    return None
                value = value if equals else next(tokens, "")
                if not re.fullmatch(r"[A-Z]+[0-9]*(?:,[A-Z]+[0-9]*)*", value):
                    return None
                filters.extend((option, value))
            elif token == "-p" and next(tokens, "") == "no:cacheprovider":
                filters.extend(("-p", "no:cacheprovider"))
            elif token in {"-k", "-m"}:
                expression = next(tokens, "")
                if not expression or expression.startswith(("-", "@")):
                    return None
                filters.extend((token, expression))
            elif token in {"-q", "-qq", "-v", "-vv"} or re.fullmatch(
                r"--tb=(?:auto|long|short|line|native|no)", token
            ):
                filters.append(token)
            else:
                return None
            continue
        path, separator, node = token.partition("::")
        path = path.replace("\\", "/")
        path = "." if path == "./" else path.removeprefix("./")
        if tool == "pytest":
            directory = discovery and not separator and (path == "." or _project_path(path.removesuffix("/")))
            if not (directory or _relative_test_file(path)) or (separator and not node):
                return None
        elif separator or (path != "." and not _project_path(path.removesuffix("/"))):
            return None
        targets.append(path + separator + node)
    if tool == "ruff" and not targets:
        targets.append(".")
    return _CheckSelection(tool, tuple(targets), tuple(filters)) if targets or discovery else None


def _pytest_selection(command: str) -> _CheckSelection | None:
    selection = _recorded_selection(command)
    return selection if selection and selection.tool == "pytest" else None


def _unbound_snapshot(record: dict) -> tuple[dict, list[dict]]:
    gate = record.get("milestone_gate")
    if not isinstance(gate, dict) or gate.get("accepted") is not False or not gate.get("requested"):
        raise ValueError("expected a rejected Unbound milestone receipt")
    replays = gate["validation_replay"]
    snapshot = next((row for row in replays if row.get("command") == "controller:behavior-acceptance"), {})
    revision, tree = (snapshot.get(key) for key in ("baseline_commit", "candidate_tree"))
    if not all(isinstance(oid, str) and _OBJECT_ID.fullmatch(oid) for oid in (revision, tree)):
        raise ValueError("receipt has no recorded baseline commit and candidate tree")
    return snapshot, replays


def _bundle_tree(git, snapshot: dict, receipt_blob: str) -> str:
    entries = [f"100644 blob {receipt_blob}\tturn.json"]
    if "probe_blob" in snapshot:
        blob = snapshot["probe_blob"]
        if not isinstance(blob, str) or not _OBJECT_ID.fullmatch(blob):
            raise ValueError("invalid archived probe object ID")
        entries.append(f"100644 blob {blob}\tprobe")
    return git("mktree", "-z", input=("\0".join(entries) + "\0").encode("ascii"))


def _export_replay_bundle(repo: Path, record: dict, destination: Path) -> dict:
    snapshot, replays = _unbound_snapshot(record)
    baseline = snapshot["baseline_commit"]
    # Give the candidate its original paths so Git can delta-compress it against
    # the baseline. Its child holds the receipt and any separately retained probe.
    receipt = {"milestone_gate": {"requested": True, "accepted": False, "validation_replay": replays}}
    with _replay_clone(repo, float("inf")) as (_, _, git):
        blob = git("hash-object", "-w", "--stdin", "--no-filters", input=json.dumps(receipt))
        candidate = _replay_commit(git, snapshot["candidate_tree"], baseline)
        tip = _replay_commit(git, _bundle_tree(git, snapshot, blob), candidate)
        git("update-ref", _BUNDLE_REF, tip)
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            draft = Path(directory).resolve() / "replay.bundle"
            git("bundle", "create", str(draft), _BUNDLE_REF, "^" + baseline, timeout=_CHECKOUT_TIMEOUT)
            replace_file(draft, destination)
    return {"ok": True, "bundle": str(destination), "baseline_commit": baseline,
            "candidate_tree": snapshot["candidate_tree"]}


@contextmanager
def _replay_input(repo: Path, receipt: Path):
    with receipt.open("rb") as stream:
        bundled = stream.readline(32) in (b"# v2 git bundle\n", b"# v3 git bundle\n")
        if not bundled:
            stream.seek(0)
            record = json.load(stream)
    if not bundled:
        yield repo, record
        return
    # Unbundle into a disposable object store that borrows the reviewer's baseline
    # and repair commits. Its refs and fetched objects disappear after this replay.
    with _replay_clone(repo, float("inf")) as (private, _, git):
        heads = git("bundle", "unbundle", str(receipt.resolve()), timeout=_CHECKOUT_TIMEOUT).split()
        if len(heads) != 2 or heads[1] != _BUNDLE_REF or not _OBJECT_ID.fullmatch(heads[0]):
            raise ValueError("expected a Blackhole rejection replay bundle")
        tip = heads[0]
        blob = git("rev-parse", "--verify", tip + ":turn.json")
        record = json.loads(git("cat-file", "blob", blob))
        snapshot, _ = _unbound_snapshot(record)
        parent = git("rev-parse", "--verify", tip + "^")
        history = git("log", "-2", "--first-parent", "--format=%T %P", "--no-notes", "--no-show-signature", tip).split()
        expected = [_bundle_tree(git, snapshot, blob), parent, snapshot["candidate_tree"], snapshot["baseline_commit"]]
        if history != expected:
            raise ValueError("bundle contents disagree with the rejection receipt")
        yield private, record


def _rejection_signature(run: dict) -> tuple | None:
    """Match the observed result, or the exit and final diagnostic of a crash."""
    code, outcome = run.get("exit_code"), run.get("outcome") or {}
    if type(code) is int and code == 0 and outcome.get("passed") is False and outcome.get("observed"):
        return "unmet", json.dumps(outcome["observed"], sort_keys=True)
    if type(code) is int and code != 0:
        return "crashed", code, run.get("stderr_tail", "").rstrip().rpartition("\n")[2]
    return None


def _verify_behavior_repair(repo: Path, snapshot: dict, repair: str, timeout: float) -> dict:
    from blackhole_agent.behavior_acceptance import _input_paths, _relative_input, historical_snapshot, observe_revisions

    baseline, rejected = snapshot["baseline_commit"], snapshot["candidate_tree"]
    original = _rejection_signature(snapshot.get("candidate", {}))
    before = _rejection_signature(snapshot.get("baseline", {}))
    if snapshot.get("ok") is not False or not before or before[0] != "unmet" or not original:
        raise ValueError("verification requires an unmet baseline and an unmet or crashed candidate in the receipt")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, timeout=30)

    for oid, kind in ((baseline, "commit"), (rejected, "tree"), (repair, "commit")):
        if not _OBJECT_ID.fullmatch(oid) or git("cat-file", "-t", oid).strip() != kind.encode():
            raise ValueError(f"expected a full Git {kind} ID: {oid}")
    if "probe_blob" in snapshot:
        blob = snapshot["probe_blob"]
        if not _OBJECT_ID.fullmatch(blob) or git("cat-file", "-t", blob).strip() != b"blob":
            raise ValueError("invalid archived acceptance probe blob")
        source = git("cat-file", "blob", blob)
    else:
        # Earlier controllers recorded a digest. Recover the probe only if its checked-out bytes agree.
        name = _relative_input(snapshot["probe"].replace("\\", "/"))
        if not name.startswith("tests/acceptance/") or not name.endswith(".py"):
            raise ValueError("invalid archived acceptance probe path")
        with tempfile.TemporaryDirectory(prefix="blackhole-archived-probe-") as directory:
            tree = Path(directory).resolve() / "checkout"
            historical_snapshot(repo, rejected, [name], tree)
            source = (tree / name).read_bytes()
    if hashlib.sha256(source).hexdigest() != snapshot.get("probe_sha256"):
        raise ValueError("archived acceptance probe does not match the recorded SHA-256")
    required, shared = _input_paths(source), snapshot["shared_inputs"]
    if required != snapshot.get("required_inputs"):
        raise ValueError("recorded replay inputs disagree with the archived acceptance probe")
    if not isinstance(shared, list) or not all(isinstance(name, str) for name in shared):
        raise ValueError("invalid shared replay inputs in receipt")
    revisions = {"baseline": baseline, "rejected": rejected, "repair": repair}
    rows = observe_revisions(repo, revisions, source, required, shared, timeout, test_revisions={"repair": rejected})
    report = {"revisions": revisions, "probe_sha256": snapshot["probe_sha256"], **rows}
    if rows["baseline"]["status"] != "unmet":
        return {**report, "ok": False, "error": "baseline no longer reports an unmet outcome"}
    if _rejection_signature(rows["rejected"]) != original:
        return {**report, "ok": False, "error": "archived candidate failure did not reproduce"}
    if rows["repair"]["status"] != "met":
        return {**report, "ok": False, "error": "repair did not meet the archived acceptance probe"}
    return {**report, "ok": True}


def _deferred_selection(row: dict) -> _CheckSelection | None:
    if (row.get("not_run") is True and row.get("ok") is False and row.get("reproduced_exit_code") is None
            and not row.get("timed_out")):
        return _recorded_selection(row.get("command"))
    return None


def _run_recorded_check(tree: Path, env: dict, python: Path | None, timeout: float, selection: _CheckSelection):
    selection.check_paths(tree)
    args = [*selection.filters, "--", *selection.targets]
    if selection.tool == "pytest":
        return _run_pytest(tree, env, python, timeout, {"argv": args})
    return _run_ruff(tree, env, python, timeout, args, read_output=diagnostic_tail)


def _check_outcome(snapshot: tuple[Path, dict, Path | None], timeout: float, selection: _CheckSelection) -> dict:
    run = _run_recorded_check(*snapshot, timeout, selection)
    return {"status": "failed" if run.returncode else "passed", "exit_code": run.returncode,
            "stdout_tail": run.stdout, "stderr_tail": run.stderr}


def _check_error(exc: Exception) -> dict:
    return {"status": "timed_out" if isinstance(exc, subprocess.TimeoutExpired) else "unavailable",
            "exit_code": None, "error": _error_detail(exc)}


def _safe_ruff_options(snapshot: tuple[Path, dict, Path | None], findings: list[dict], timeout: float) -> list[str]:
    # Ruff combines extend-safe-fixes across configuration layers. An empty CLI list does not reset it.
    # Ask the installed Ruff which rules the project explicitly promotes, including nested configurations.
    directories = {}
    for row in findings:
        name = Path(row["filename"])
        directories.setdefault(name.parent, name.as_posix())
    promoted = set()
    for name in directories.values():
        settings = _run_ruff(*snapshot, timeout, ["--show-settings", "--", name])
        settings.check_returncode()
        table = re.search(r"(?m)^linter\.safety_table\.forced_safe = \[([^\]]*)\]", settings.stdout)
        if table is None:
            raise ValueError("could not determine the archived Ruff fix-safety settings")
        for rule in table[1].splitlines():
            if rule.strip():
                match = re.fullmatch(r"\s*[\w-]+ \(([A-Z]+\d+)\),?\s*", rule)
                if match is None:
                    raise ValueError(f"unrecognized Ruff fix-safety entry: {rule.strip()}")
                promoted.add(match[1])
    options = ["--no-unsafe-fixes"]
    if promoted:
        options.extend(["--config", "lint.extend-unsafe-fixes=" + json.dumps(sorted(promoted))])
    return options


def _prepare_ruff_fix(snapshot: tuple[Path, dict, Path | None], lint: _CheckSelection,
                      timeout: float, unsafe: bool, patch: Path) -> dict:
    tree, env, python = snapshot
    findings = _observe_lint(*snapshot, timeout, lint)
    if not findings:
        return {"error": "Ruff passed on the archived candidate"}
    evidence = {"reproduced_rules": sorted({row.get("code") or "unclassified" for row in findings})}
    # Capture only the fixer's edits. Health checks can write their own files.
    git = partial(run_captured_process, cwd=tree, env=env, timeout=timeout)
    git(["git", "diff", "--quiet", "--no-ext-diff", "HEAD", "--"]).check_returncode()
    policy = ["--unsafe-fixes"] if unsafe else _safe_ruff_options(snapshot, findings, timeout)
    fixed = _run_ruff(tree, env, python, timeout, _ruff_args(lint, "--fix", *policy), read_output=diagnostic_tail)
    if fixed.returncode:
        return {**evidence, "error": "Ruff could not repair all selected findings",
                "stdout_tail": fixed.stdout, "stderr_tail": fixed.stderr}
    git(["git", "diff", "--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
         "--src-prefix=a/", "--dst-prefix=b/", f"--output={patch}", "HEAD", "--"]).check_returncode()
    if not patch.stat().st_size:
        return {**evidence, "error": "Ruff produced no tracked source changes"}
    return evidence


def _write_ruff_patch(repo: Path, record: dict, destination: Path, timeout: float, unsafe: bool) -> dict:
    promotion = record.get("promotion_result") or {}
    checks = promotion.get("health_checks") or []
    exits = [row.get("returncode") for row in checks]
    if (not exits or promotion.get("promoted") is True or any(type(code) is not int for code in exits)
            or any(exits[:-1]) or exits[-1] != 1 or any(row.get("timed_out") for row in checks)):
        raise ValueError("expected a supervisor promotion rejected by its final recorded Ruff check")
    selections = []
    for row in checks:
        selection = _tool_selection(row["command"], discovery=True)
        if selection is None:
            raise ValueError(f"unsupported recorded health command: {row['command']!r}")
        selections.append(selection)
    lint = selections[-1]
    if lint.tool != "ruff":
        raise ValueError("the failing health command must be a Ruff check")
    if destination.exists():
        raise FileExistsError(f"patch destination already exists: {destination}")

    revision = promotion["candidate_head"]
    report = {"ok": False, "candidate_commit": revision, "checks": [], "unsafe_fixes": unsafe}
    with tempfile.TemporaryDirectory(prefix="blackhole-ruff-repair-") as directory:
        patch = Path(directory).resolve() / "repair.patch"
        with _checkout(repo, revision, timeout) as snapshot:
            report.update(_prepare_ruff_fix(snapshot, lint, timeout, unsafe, patch))
            if "error" in report:
                return report
        with _checkout(repo, revision, timeout) as snapshot:
            tree, env, _ = snapshot
            applied = run_captured_process(["git", "apply", "--index", "--whitespace=nowarn", "--", str(patch)],
                                           cwd=tree, env=env, timeout=timeout)
            applied.check_returncode()
            for row, selection in zip(checks, selections):
                if selection.tool == "ruff":
                    # Stay read-only even when the archived ruff.toml enables fixes.
                    findings = _observe_lint(*snapshot, timeout, selection)
                    outcome = {"status": "failed" if findings else "passed",
                               "exit_code": int(bool(findings)), "findings": findings}
                else:
                    outcome = _check_outcome(snapshot, timeout, selection)
                report["checks"].append({"command": row["command"], **outcome})
                if outcome["exit_code"]:
                    return {**report, "error": "patched candidate failed a recorded health check"}
        # Publish complete bytes atomically, even when two reviewers choose the same output.
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".ruff-publish-", dir=destination.parent) as staging:
            verified = Path(staging) / "verified.patch"
            shutil.copyfile(patch, verified)
            if os.name == "nt":
                verified.rename(destination)  # Windows rename is exclusive, including on volumes without hard links.
            else:
                os.link(verified, destination)
    return {**report, "ok": True, "patch": str(destination)}


def _run_deferred_checks(repo: Path, baseline: str, candidate: str, replays: list[dict], timeout: float) -> dict:
    checks = []
    for row in replays:
        if row.get("not_run") is not True:
            continue
        result = {"command": row.get("command"), "exit_code": None, "status": "unsupported"}
        checks.append(result)
        selection = _deferred_selection(row)
        if selection is None:
            continue
        try:
            # A previous validator may have written files. Start each observation at the recorded tree.
            with _checkout(repo, baseline, timeout, candidate_tree=candidate) as snapshot:
                result.update(_check_outcome(snapshot, timeout, selection))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            result.update(_check_error(exc))
    if not checks:
        return {"ok": False, "candidate_tree": candidate, "checks": [], "error": "no deferred checks in receipt"}
    return {"ok": all(check["status"] == "passed" for check in checks), "candidate_tree": candidate, "checks": checks}


def _replay_post_merge(repo: Path, promotion: dict, timeout: float) -> dict:
    """Reconstruct the supervisor's fail-fast health sequence after a fast-forward rollback."""
    pre_merge, post_merge = promotion["health_checks"], promotion["post_merge_health_checks"]
    commands = [row["command"] for row in pre_merge]
    exits = [row.get("returncode") for row in post_merge]
    failed_last = exits and all(type(code) is int for code in exits) and not any(exits[:-1]) and exits[-1] != 0
    pre_merge_passed = all(type(row.get("returncode")) is int and row["returncode"] == 0 for row in pre_merge)
    if (not failed_last or not pre_merge_passed or promotion.get("promoted") is True
            or commands[:len(post_merge)] != [row["command"] for row in post_merge]):
        raise ValueError("post-merge checks must be a failed prefix of the successful pre-merge health commands")

    selections, checks = [], []
    for index, command in enumerate(commands):
        selection = _tool_selection(command, discovery=True)
        if selection is None:
            raise ValueError(f"unsupported post-merge health command at position {index + 1}: {command!r}")
        selections.append(selection)
        recorded = {"status": "not_run", "exit_code": None}
        if index < len(post_merge):
            original = post_merge[index]
            recorded = {"status": "failed" if exits[index] else "passed", "exit_code": exits[index],
                        "stdout_tail": original.get("stdout_tail", ""), "stderr_tail": original.get("stderr_tail", "")}
        checks.append({"command": command, "recorded": recorded})

    target, candidate = promotion["target_before"], promotion["candidate_head"]
    if not all(isinstance(oid, str) and _OBJECT_ID.fullmatch(oid) for oid in (target, candidate)):
        raise ValueError("post-merge replay requires full target and candidate commit IDs")
    if promotion.get("rollback_succeeded") and promotion.get("target_after", target) != target:
        raise ValueError("the recorded rollback result disagrees with the original target commit")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    ancestry = run_captured_process(["git", "merge-base", "--is-ancestor", target, candidate], cwd=repo,
                                    env={**env, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}, timeout=timeout)
    if ancestry.returncode:
        raise ValueError("the recorded commits do not establish a fast-forward to the candidate")

    report = {"phase": "post_merge", "cases": [], "checks": checks}
    for role, revision in (("target", target), ("candidate", candidate)):
        for check in checks:
            check[role] = {"status": "not_run", "exit_code": None}
        index = 0
        deadline = time.monotonic() + timeout
        try:
            # Commands in one supervisor pass can consume files produced by their predecessors.
            with _checkout(repo, revision, timeout, deadline=deadline) as snapshot:
                for index, selection in enumerate(selections):
                    outcome = _check_outcome(snapshot, deadline - time.monotonic(), selection)
                    checks[index][role] = outcome
                    if outcome["exit_code"]:
                        break
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            checks[index][role] = _check_error(exc)
        report[role] = {"commit": revision, "status": checks[index][role]["status"]}
    report["ok"] = report["candidate"]["status"] == "passed" and report["target"]["status"] in {"passed", "failed"}
    return report


def _archived_call(checks, node):
    for check in checks:
        if not check.get("returncode") or check.get("timed_out"):
            continue
        for report in check.get("pytest_failures") or ():
            if report.get("phase") == "call" and report.get("nodeid") == node:
                return node, report
        for kind, row in _failed_tests([check]):
            if kind == "call" and (row == node or row.startswith(node + " - ")):
                return row, {}
    return None


def _unbound_context(replays: list[dict], node: str = "", *, by_order: bool = False):
    commands = [row for row in replays if row.get("command") != "controller:behavior-acceptance"]
    fallback = None
    for position, row in enumerate(commands):
        selection = _failed_pytest_selection(row)
        if not selection or (node and node.partition("::")[0] not in selection.files):
            continue
        checks = [{**row, "returncode": row["reproduced_exit_code"]}]
        context = selection, checks, commands[:position + 1]
        if not node or _archived_call(checks, node):
            return context
        if by_order:
            cases, _ = _recorded_cases(checks, row, selection.files)
            if any(name == node or name.startswith(node + " - ") for _, name in cases):
                return context
            if fallback is None:
                fallback = context
    if fallback is not None:
        return fallback
    raise ValueError("no failed standalone pytest replay with supported test selectors in receipt")


def _failed_pytest_selection(row: dict) -> _CheckSelection | None:
    if not (selection := _pytest_selection(row.get("command"))):
        return None
    if row.get("timed_out") is not True:
        return selection if row.get("reproduced_exit_code") in (1, 2) else None
    witness = row.get("pytest_timeout")
    node, phase = (witness.get(key) for key in ("nodeid", "phase")) if isinstance(witness, dict) else (None, None)
    if isinstance(node, str) and "::" in node and node.partition("::")[0] in selection.files:
        return selection if phase in ("setup", "call", "teardown") else None
    return None


def _recorded_cases(checks: list[dict], failed: dict, files: list[str]) -> tuple[list[tuple[str, str]], dict]:
    original = {}
    reports = [failed["pytest_timeout"]] if files and failed.get("timed_out") else failed.get("pytest_failures") or ()
    for report in reports:
        phase, node = report["phase"], report["nodeid"]
        file = node.partition("::")[0]
        if phase in {"setup", "call", "teardown", "collection"} and file in files:
            original.setdefault((phase, file if phase == "collection" else node), report)
    return list(original) or _failed_tests(checks), original


def _verify_pytest_check(repo: Path, baseline: str, tree: str, repair: str, row: dict,
                         selection: _CheckSelection | None, timeout: float) -> dict:
    if selection is None:
        return {"ok": False, "cases": [], "error": "unsupported pytest selection, exit, or stalled phase"}
    files = selection.files
    rows, original = _recorded_cases([{**row, "returncode": row.get("reproduced_exit_code")}], row, files)
    if not rows:
        return {"ok": False, "files": files, "cases": [], "error": "no recorded pytest failure or stalled phase"}
    observe = partial(_observe, repo, rows=list(dict.fromkeys(node for _, node in rows)),
                      context=selection, identify_tests=True, timeout=timeout)
    stalled = bool(row.get("timed_out"))
    before = observe(baseline, candidate_tree=tree, watch_timeout=stalled)
    after = observe(repair)
    cases = _compare_cases(rows, before, after, original, archived_timeout=stalled, verify_repair=True)
    del before["cases"], after["cases"]
    same_tests = bool(before.get("test_files")) and before["test_files"] == after.get("test_files")
    if not same_tests:
        for case in cases:
            case["outcome"] = "unverified"
    ok = same_tests and after.get("exit_code") == 0 and all(case["outcome"] == "repaired" for case in cases)
    return {"ok": ok, "files": files, "same_test_files": same_tests, "cases": cases, "rejected": before, "repair": after}


def _verify_pytest_batch(repo: Path, baseline: str, tree: str, repair: str, replays: list[dict], timeout: float) -> dict:
    checks = []
    for row in replays:
        if row.get("not_run") or not (row.get("reproduced_exit_code") or row.get("timed_out")):
            continue
        command = row.get("command")
        selection = _failed_pytest_selection(row)
        if not (selection or row.get("pytest_failures") or row.get("pytest_timeout") or _PYTEST_LAUNCH.match(str(command))):
            continue
        try:
            result = _verify_pytest_check(repo, baseline, tree, repair, row, selection, timeout)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            result = {"ok": False, "error": _error_detail(exc), "cases": []}
        checks.append({"command": command, **result})
    if not checks:
        raise ValueError("no failed standalone pytest replay in receipt")
    if len(checks) == 1:
        return {**checks[0], "checks": checks}
    cases = [{**case, "command": check["command"]} for check in checks for case in check["cases"]]
    return {"ok": all(check["ok"] for check in checks), "rejected": {"tree": tree}, "repair": {"commit": repair},
            "checks": checks, "cases": cases}


def _removals(items: list[_Item], *, keep: _Item | None = None, grouped: bool = True):
    removable = [item for item in items if item != keep]
    width = max(1, len(removable) // 2) if grouped else 1
    while width:
        for start in range(0, len(removable), width):
            excluded = set(removable[start:start + width])
            yield [item for item in items if item not in excluded]
        width //= 2


def _reduce_order(items: list[_Item], victim: _Item, verdict: Callable[[list[_Item]], str], *, grouped: bool = True):
    """Keep the original order and require a passing control for each remaining predecessor."""
    while True:
        for subset in chain(([victim],), _removals(items, keep=victim, grouped=grouped)):
            if subset == items:
                continue
            status = verdict(subset)
            if status == "matched":
                items = subset
                break
            if status != "passed":
                return items, False
        else:
            return items, True


def _isolate_changes(repo: Path, baseline: str, candidate: str, tree: str | None, node: str, row: str,
                     context: _CheckSelection | None, timeout: float, original: dict) -> dict:
    """Find one file set sufficient for the recorded call failure, with a passing control per file."""
    deadline = time.monotonic() + timeout

    def observe(repository, revision, snapshot=None):
        run = _observe(repository, revision, [row], timeout, candidate_tree=snapshot, context=context, deadline=deadline)
        case = _case_observation(run, row, "call")
        if case.get("nodeid") != node:
            return {"status": "unavailable", "error": run.get("error") or "recorded test did not run"}
        if case["status"] == "passed" and any(_case_observation(run, row, phase)["status"] != "passed"
                                              for phase in ("setup", "teardown")):
            return {"status": "incomplete", "nodeid": node}
        return case

    before, after = observe(repo, baseline), observe(repo, candidate, tree)
    report = {"ok": False, "nodeid": node, "target": {"commit": baseline, **before},
              "candidate": {**({"tree": tree} if tree else {"commit": candidate}), **after}}
    fingerprint = after.get("failure")
    if (before["status"] != "passed" or after["status"] != "failed" or not fingerprint
            or original.get("message", after.get("message")) != after.get("message")):
        return {**report, "error": "the named test must pass at the target and reproduce its failure at the candidate"}

    # Hybrid trees and their index exist only in this clone. Each pytest execution
    # gets its own checkout, environment and durable state, even when it edits files.
    with _replay_clone(repo, deadline) as (private, env, _):
        def git(*args, input_bytes=None):
            # Only local tree/index operations run here. Pytest and checkout still run in owned process trees.
            command = ["git", "-c", f"core.hooksPath={private.parent / 'no-hooks'}",
                       "-c", "core.fsmonitor=false", *args]
            data = subprocess.check_output(command, cwd=private, env={**env, "GIT_NO_LAZY_FETCH": "1"},
                                           input=input_bytes, stderr=subprocess.PIPE, timeout=max(0, deadline - time.monotonic()))
            return data.decode("utf-8", "surrogateescape").rstrip("\r\n")

        def changes(revision):
            fields = git("diff", "--raw", "--no-abbrev", "--no-ext-diff", "--no-renames", "--ignore-submodules=none",
                         "-z", baseline, revision, "--").split("\0")
            entries = {}
            for header, path in zip(fields[::2], fields[1::2]):
                _, mode, _, oid, _ = header.split()
                entries[path] = f"{mode} {oid}\t{path}\0"
            return entries

        edits = changes(tree or candidate)
        cache = {}

        def trial(subset):
            key = tuple(subset)
            if key not in cache:
                git("read-tree", "--no-sparse-checkout", baseline)
                chosen = {path: edits[path] for path in subset}
                # Mode 000000 sorts first: remove former entries before a file/directory replacement.
                records = "".join(sorted(chosen.values())).encode("utf-8", "surrogateescape")
                git("update-index", "-z", "--index-info", input_bytes=records)
                hybrid = git("write-tree")
                if changes(hybrid) != chosen:
                    cache[key] = {"status": "unavailable", "error": "paths cannot be staged independently"}
                else:
                    cache[key] = observe(private, _replay_commit(git, hybrid, baseline))
            return cache[key]

        witness = list(edits)
        if trial([])["status"] != "passed" or trial(witness).get("failure") != fingerprint:
            return {**report, "error": "the endpoint verdicts did not reproduce on the file changes alone"}
        while True:
            for subset in _removals(witness):
                if trial(subset).get("failure") == fingerprint:
                    witness = subset
                    break
            else:
                break
        controls = [{"omitted": path, **trial([item for item in witness if item != path])} for path in witness]
        report.update(paths_examined=len(edits), trials=len(cache), controls=controls, reproducer=trial(witness))
        if not witness or any(item["status"] != "passed" for item in controls):
            return {**report, "error": "single-file removal did not establish a passing control"}
        return {**report, "ok": True, "paths": witness}


def _isolate_context(node: str, selection: _CheckSelection, rows: list[tuple[str, str]],
                     observe: Callable[..., dict], *, by_node: bool, original: dict, commands: list[dict]) -> dict:
    """Minimize a reproduced failure with ordered tests or with whole modules."""
    victim, separator, case_name = node.partition("::")
    files = selection.files
    result = {"status": "inconclusive", "nodeid": node}
    if not (separator and case_name and victim in files and len(set(selection.targets)) == len(selection.targets)):
        return {**result, "error": "expected a test node in a unique module selection"}
    full = observe([node], context=selection, test_order=[] if by_node else None)
    archived = {phase for phase, row in rows if row == node or row.startswith(node + " - ")}
    stages = [phase for phase in ("setup", "call", "teardown")
              if not archived or phase in archived or (phase != "call" and "fixture" in archived)]
    phases = [case for phase in stages if (case := _case_observation(full, node, phase)).get("nodeid") == node]
    failure = next((item for item in phases if item.get("failure")), None)
    if not failure:
        if archived and phases and all(item["status"] == "passed" for item in phases):
            result["status"] = "not_reproduced"
            if by_node and len(commands) > 1:
                return _isolate_command_order(node, selection, original, observe, commands, full)
        return {**result, **({"error": full["error"]} if "error" in full else {})}
    phase, fingerprint = failure["phase"], failure["failure"]
    message = original.get((phase, node), {}).get("message")
    if by_node and message and message != failure.get("message"):
        return {**result, "error": "replayed failure differs from the archived phase report"}
    field = "nodes" if by_node else "files"
    items = full.get("test_order", []) if by_node else files
    if by_node and (node not in items or len(items) != len(set(items))):
        return {**result, "error": "expected unique test nodes in the observed execution order"}
    victim = node if by_node else victim
    tried, trials = {}, []
    result.update(phase=phase, failure=fingerprint, trials=trials, **{field: items})

    def trial(subset: list[str]) -> dict:
        key = tuple(subset)
        if key not in tried and len(tried) < 32:
            targets = selection.targets if by_node else tuple(
                target for target in selection.targets if target.partition("::")[0] in subset
            )
            run = observe([node], context=replace(selection, targets=targets), test_order=subset if by_node else None)
            case = _case_observation(run, node, phase)
            if by_node and run.get("test_order") != subset:
                case.update(status="selection_changed", failure=None)
            incident = {field: subset, **case, "error": run.get("error")}
            tried[key] = incident
            trials.append(incident)
        return tried.get(key, {})

    if by_node and (prefix := items[:items.index(node) + 1]) != items:
        if trial(prefix).get("failure") != fingerprint:
            return result
        result[field] = prefix

    def verdict(subset):
        observation = trial(subset)
        if observation.get("nodeid") != node:
            return "inconclusive"
        return "matched" if observation.get("failure") == fingerprint else observation["status"]

    witness, proved = _reduce_order(result[field], victim, verdict, grouped=by_node)
    result[field] = witness
    if proved:
        local, dependent = ("test_local", "order_dependent") if by_node else ("module_local", "cross_module")
        result["status"] = local if witness == [victim] else dependent
    return result


def _isolate_command_order(node: str, selection: _CheckSelection, original: dict,
                           observe: Callable[..., dict], commands: list[dict], alone: dict) -> dict:
    target = len(commands)
    trials = []
    result = {"nodeid": node, "status": "inconclusive", "trials": trials}
    messages = {phase: row["message"] for (phase, name), row in original.items()
                if name == node and row.get("message")}
    if not messages:
        return {**result, "error": "command isolation requires the archived failure phase and message"}
    predecessors = {}
    for index, row in enumerate(commands[:-1], 1):
        if row.get("not_run"):
            continue
        check = _recorded_selection(row.get("command"))
        if check is None or row.get("reproduced_exit_code") != 0 or row.get("ok") is False or row.get("timed_out"):
            return {**result, "error": f"cannot reconstruct preceding validation command {index}"}
        predecessors[index] = check

    def outcome(run):
        cases = [_case_observation(run, node, phase) for phase in ("setup", "call", "teardown")]
        for case in cases:
            if (case.get("failure") and case.get("message") == messages.get(case["phase"])
                    and case.get("nodeid") == node and run.get("exit_code") == commands[-1]["reproduced_exit_code"]):
                return case
        if run.get("exit_code") == 0 and all(c.get("nodeid") == node and c["status"] == "passed" for c in cases):
            return cases[1]
        return {"status": "inconclusive", "error": run.get("error") or "the archived failure did not match"}

    cache = {}

    def trial(positions):
        key = tuple(positions)
        if key not in cache and len(cache) < 32:
            run = alone if positions == [target] else observe(
                [node], context=selection, predecessors=tuple(predecessors[i] for i in positions[:-1]))
            cache[key] = {"positions": positions, **outcome(run)}
            trials.append(cache[key])
        return cache.get(key, {"status": "inconclusive"})

    if trial([target])["status"] != "passed":
        return {**result, "error": "the target validation did not pass on its own"}
    positions = [*predecessors, target]
    full = trial(positions)
    if full["status"] == "passed":
        return {**result, "status": "not_reproduced"}
    if not (fingerprint := full.get("failure")):
        return {**result, "error": full.get("error", "the original command sequence was inconclusive")}

    def verdict(subset):
        observed = trial(subset)
        return "matched" if observed.get("failure") == fingerprint else observed["status"]

    witness, proved = _reduce_order(positions, target, verdict)
    if not proved:
        return {**result, "error": "an omitted-command control did not establish necessity"}
    return {**result, "status": "cross_command", "phase": full["phase"], "failure": fingerprint,
            "positions": witness, "commands": [commands[i - 1]["command"] for i in witness]}


def replay_promotion(repo: Path, receipt: Path, *, timeout: float = 120, isolate_node: str = "",
                     repair_commit: str = "", order_node: str = "", run_deferred: bool = False,
                     change_node: str = "", behavior_repair: str = "", export_bundle: Path | None = None,
                     ruff_patch: Path | None = None, unsafe_fixes: bool = False) -> dict[str, Any]:
    """Recover recorded checks from a local receipt or a portable rejection bundle."""
    try:
        if repair_commit and not _OBJECT_ID.fullmatch(repair_commit):
            raise ValueError("repair verification requires a full Git commit ID and the original test selection")
        modes = (isolate_node, order_node, repair_commit, behavior_repair, run_deferred, change_node, export_bundle, ruff_patch)
        if sum(map(bool, modes)) > 1:
            raise ValueError("select one replay mode")
        if unsafe_fixes and ruff_patch is None:
            raise ValueError("--unsafe-fixes requires --write-ruff-patch")
        with _replay_input(repo.resolve(), receipt) as (source, record):
            if ruff_patch is not None:
                return _write_ruff_patch(source, record, ruff_patch, timeout, unsafe_fixes)
            if export_bundle is not None:
                if export_bundle.resolve() == receipt.resolve():
                    raise ValueError("choose a bundle destination different from the input receipt")
                return _export_replay_bundle(source, record, export_bundle)
            return _diagnose(source, record, timeout, isolate_node=isolate_node, repair_commit=repair_commit,
                             order_node=order_node, run_deferred=run_deferred, change_node=change_node,
                             behavior_repair=behavior_repair)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": _error_detail(exc), "cases": []}


def _diagnose(repo: Path, record: dict, timeout: float, *, isolate_node: str, repair_commit: str,
              order_node: str, run_deferred: bool, change_node: str, behavior_repair: str) -> dict[str, Any]:
    context = candidate_tree = None
    if run_deferred or behavior_repair or "milestone_gate" in record:
        snapshot, replays = _unbound_snapshot(record)
        if behavior_repair:
            return _verify_behavior_repair(repo, snapshot, behavior_repair, timeout)
        target_id, candidate_tree = snapshot["baseline_commit"], snapshot["candidate_tree"]
        if run_deferred:
            return _run_deferred_checks(repo, target_id, candidate_tree, replays, timeout)
        if repair_commit:
            return _verify_pytest_batch(repo, target_id, candidate_tree, repair_commit, replays, timeout)
        context, checks, commands = _unbound_context(replays, change_node or order_node, by_order=bool(order_node))
        candidate_id = target_id
    else:
        if isolate_node or order_node or repair_commit:
            raise ValueError("isolation and repair verification require a rejected Unbound pytest receipt")
        promotion = record["promotion_result"]
        if change_node and promotion.get("promoted") is True:
            raise ValueError("file isolation requires a rejected promotion")
        checks = promotion["health_checks"]
        target_id, candidate_id = (promotion.get(key) for key in ("target_before", "candidate_head"))
        post = promotion.get("post_merge_health_checks") or []
        if not change_node and (promotion.get("rollback_attempted") or any(check.get("returncode") for check in post)):
            return {"pass_id": record.get("pass_id"), **_replay_post_merge(repo, promotion, timeout)}
    files = context.files if context else []
    identity = {"files": files} if context else {"pass_id": record.get("pass_id")}
    if change_node:
        if "::" not in change_node or not (incident := _archived_call(checks, change_node)):
            raise ValueError("expected the exact node ID of an archived pytest call failure")
        row, report = incident
        return {**identity, **_isolate_changes(repo, target_id, candidate_id, candidate_tree, change_node, row,
                                               context, timeout, report)}
    failed = next((check for check in checks if check.get("returncode") or check.get("timed_out")), {})
    if failed.get("command") in (["ruff", "check", "."], ["uv", "run", "ruff", "check", "."]):
        with _checkout(repo, target_id, timeout) as old, _checkout(repo, candidate_id, timeout) as new:
            before, after = (_observe_lint(*snapshot, timeout) for snapshot in (old, new))
            return {"ok": True, **identity, "target": {"commit": target_id},
                    "candidate": {"commit": candidate_id}, "cases": [],
                    "lint": {"findings": _compare_lint(before, after, old[0], new[0])}}
    archived_timeout = bool(context and failed.get("timed_out"))
    if archived_timeout and (isolate_node or order_node):
        raise ValueError("timeout replay requires the full module selection")
    rows, original = _recorded_cases(checks, failed, files)
    observe = partial(_observe, repo, candidate_id, timeout=timeout, candidate_tree=candidate_tree,
                      watch_timeout=archived_timeout)
    if isolate_node or order_node:
        field = "test_order_isolation" if order_node else "module_isolation"
        bounded = partial(observe, deadline=time.monotonic() + timeout)
        isolation = _isolate_context(isolate_node or order_node, context, rows, bounded,
                                     by_node=bool(order_node), original=original, commands=commands)
        return {**identity, "candidate": {"tree": candidate_tree}, "cases": [], field: isolation,
                "ok": isolation["status"] not in {"inconclusive", "not_reproduced"}}
    candidate = None
    if not rows:
        if context is None:
            raise ValueError("no named pytest failures or supported Ruff check in the recorded summary")
        # A quiet or truncated receipt may never have named the original failures.
        # Run the candidate shard once and use its structured phase reports as selectors.
        candidate = observe([], context=context)
        rows = [(phase, node) for node, (_, phases) in candidate["cases"].items()
                for phase, observation in phases.items() if observation["status"] == "failed"]
        if not rows:
            return {"ok": False, **identity, "cases": [], "candidate": candidate,
                    "error": candidate.get("error") or "no named pytest failures reproduced in the recorded shard"}
    selections = list(dict.fromkeys(row for _, row in rows))
    target = _observe(repo, target_id, selections, timeout, context=context, watch_timeout=archived_timeout)
    candidate = candidate or observe(selections, context=context)
    cases = _compare_cases(rows, target, candidate, original, archived_timeout=archived_timeout)
    del target["cases"], candidate["cases"]
    return {"ok": all(case["outcome"] != "inconclusive" for case in cases), **identity,
            "target": target, "candidate": candidate, "cases": cases}
