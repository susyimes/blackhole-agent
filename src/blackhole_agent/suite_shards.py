"""Run bounded pytest shards and resume passes against the same working inputs.

Shared inputs include the pytest interpreter's installed distribution records
and tracked, nonignored, or standalone project files. Workers without import
evidence depend on every discovered test file.
On a collection interruption, a serial worker can re-import surviving modules.
Previously entered test cases keep their original positions across retries.
Use --no-resume for external state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import closing, nullcontext
from functools import cached_property
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Mapping, Sequence
from uuid import uuid4

from blackhole_agent.file_guard import atomic_write_json, file_guard, try_file_guard
from blackhole_agent.process_capture import ProcessCancelled, run_captured_process
from blackhole_agent.suite_inputs import (
    PYTEST_PREFLIGHT_TIMEOUT, discover_suite, file_digest, inputs_digest, list_test_files as list_test_files,
    resolve_pytest_command, shard_claim_directory, suite_inputs,
)
from blackhole_agent.validation_env import interpreter_fingerprint

DEFAULT_SHARD_COUNT = 8
DEFAULT_SHARD_TIMEOUT = 600
DEFAULT_LEDGER = Path("artifacts") / "suite-shards-ledger.json"


def shard_files(
    files: Sequence[Path],
    shard_count: int,
    weights: Mapping[str | Path, float] | None = None,
) -> list[list[Path]]:
    """Deal round-robin initially, then pack longest-running files first."""
    count = min(max(1, int(shard_count)), len(files))
    if not weights:
        ordered = sorted(files)
        return [ordered[i::count] for i in range(count)]
    shards: list[list[Path]] = [[] for _ in range(count)]
    loads = [0.0] * count
    costs = {path: float(weights.get(path, weights.get(path.name, 0.0))) for path in files}
    ordered = sorted(files, key=lambda path: (-costs[path], str(path)))
    for path in ordered:
        index = min(range(count), key=lambda i: (loads[i], len(shards[i]), i))
        shards[index].append(path)
        loads[index] += costs[path]
    return [shard for shard in shards if shard]


def shard_digest(repo_root: Path, files: Sequence[Path], *, contents: Mapping[Path, bytes] | None = None) -> str:
    root = Path(repo_root).resolve()
    entries = []
    for path in files:
        name = os.fsencode(path.absolute().relative_to(root).as_posix())
        entries.append((name, contents[path] if contents is not None else file_digest(path)))
    # A different collection order can execute a different set of imports.
    return inputs_digest(entries, ordered=True)


_DURATION_LINE = re.compile(r"^\s*(\d+(?:\.\d+)?)s\s+(?:call|setup|teardown)\s+(\S+?)\s*$")


def parse_test_durations(output: str) -> tuple[dict[str, float], list[dict[str, Any]]]:
    """Read pytest terminal durations when a parallel worker owns the reporting."""
    per_test: dict[str, float] = {}
    for line in output.splitlines():
        match = _DURATION_LINE.match(line)
        if not match:
            continue
        seconds = float(match.group(1))
        nodeid = match.group(2)
        per_test[nodeid] = per_test.get(nodeid, 0.0) + seconds
    return _duration_profile(per_test)


def _duration_profile(per_test: dict[str, float]) -> tuple[dict[str, float], list[dict[str, Any]]]:
    per_file: dict[str, float] = {}
    for nodeid, seconds in per_test.items():
        name = nodeid.partition("::")[0].replace("\\", "/")
        per_file[name] = per_file.get(name, 0.0) + seconds
    slowest = sorted(per_test.items(), key=lambda item: (-item[1], item[0]))[:10]
    return (
        {name: round(value, 3) for name, value in sorted(per_file.items())},
        [{"test": nodeid, "seconds": round(value, 3)} for nodeid, value in slowest],
    )


def ledger_file_weights(ledger: Mapping[str, Any], *, bucket_seconds: float = 10.0) -> dict[str, float]:
    """Bucket the slowest recorded time per file, including partial runs."""
    weights: dict[str, float] = {}
    shards = ledger.get("shards") if isinstance(ledger, Mapping) else None
    if not isinstance(shards, Mapping):
        return weights
    for record in shards.values():
        durations = record.get("file_durations") if isinstance(record, Mapping) else None
        if not isinstance(durations, Mapping):
            continue
        for name, seconds in durations.items():
            try:
                value = float(seconds)
            except (TypeError, ValueError):
                continue
            weights[str(name)] = max(weights.get(str(name), 0.0), value)
    if bucket_seconds <= 0:
        return weights
    return {name: math.ceil(value / bucket_seconds) * bucket_seconds for name, value in weights.items()}


def _load_ledger(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("shards"), dict):
            return payload
    except (OSError, ValueError):
        pass
    return {"shards": {}}


def _save_shard(path: Path, key: str, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_guard(path):
        ledger = _load_ledger(path)
        ledger["shards"][key] = record
        atomic_write_json(path, ledger)


def _claimed_shards(
    shards: list[list[Path]], files: list[Path], ledger: Path | None,
) -> Iterator[tuple[int, list[Path], bool]]:
    """Keep the OS claim across result lookup, pytest and publication. Skip busy work until other shards finish."""
    pending = dict(enumerate(shards))
    # The first module's position is unique per partition and stable for matching input inventories.
    # Revisions and rebalancing can reuse the same bounded set of permanent guard files.
    positions = {path: str(index) for index, path in enumerate(files)}
    directory = shard_claim_directory(ledger) if ledger else None
    if directory is not None and pending:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            directory = None  # An unwritable ledger must still permit a local test run.
    while pending:
        for index, group in pending.items():
            try:
                lease = try_file_guard(directory / positions[group[0]]) if directory else nullcontext()
            except OSError:
                lease = nullcontext()
            if lease is not None:
                break
        else:
            time.sleep(0.1)
            continue
        with lease:
            pending.pop(index)
            yield index, group, not pending


def _reusable_result(
    current: dict, at_start: dict, context: str, execution_context: str, test_hashes: dict[str, str],
) -> dict | None:
    dependencies = current.get("test_dependencies")
    verified_pass = (current.get("context") == context and current.get("status") == "passed"
                     and current.get("exit_code") == current.get("pytest_exit_code") == 0
                     and isinstance(dependencies, dict) and dependencies.items() <= test_hashes.items())
    shared = (current.get("run_id") and current["run_id"] != at_start.get("run_id")
              and current.get("execution_context") == execution_context)
    if shared and (verified_pass or current.get("status") in {"failed", "timed_out", "error"}):
        internal = {"context", "test_dependencies", "execution_context", "run_id"}
        return {**{key: value for key, value in current.items() if key not in internal},
                "resumed": verified_pass, "shared": True}
    if verified_pass:
        return {"status": "passed", "exit_code": 0, "resumed": True, "duration_seconds": current.get("duration_seconds")}
    return None


def _test_dependencies(directory: Path, hashes: dict[str, str]) -> dict[str, str]:
    try:
        names = json.loads((directory / "test-imports.json").read_bytes())
        if isinstance(names, list):
            return {name: hashes[name] for name in names}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return hashes  # Missing or incomplete observation, e.g. xdist or a nested Python process.


class _CaseWatch:
    """Read flushed phase transitions outside pytest, including when its interpreter is stuck."""

    def __init__(self, directory: Path, stream: BinaryIO, seconds: float | None, collection_seconds: float | None = None):
        self.directory = directory
        self.stream = stream
        self.seconds = seconds
        self.collection_seconds = collection_seconds
        self.collection_interruptions: list[dict[str, Any]] = []
        self.omitted: set[str] = set()
        self.module_nodeid = ""
        self.maxfail = 0
        self.entered: set[int] = set()
        self.timeouts: list[dict[str, str]] = []
        self.crashes: list[dict[str, Any]] = []
        self.failures: list[dict[str, str]] = []
        self.durations: dict[str, float] = {}
        self.active: tuple[int | str, str] | None = None
        self.phase_reported = False
        self.started = 0.0
        self.worker_expired = False
        self.pytest_exit: int | None = None

    @cached_property
    def collection(self) -> dict[str, Any]:
        # Pytest flushes the selection before reporting the first case.
        return json.loads((self.directory / "collection.json").read_bytes())

    def describe(self, index: int | str, phase: str) -> dict[str, str]:
        return {"nodeid": index if isinstance(index, str) else self.collection["nodeids"][index], "phase": phase}

    def refresh(self) -> None:
        while True:
            offset = self.stream.tell()
            line = self.stream.readline()
            if not line.endswith(b"\n"):
                self.stream.seek(offset)
                return
            index, event, value = json.loads(line)
            if event == "pytest_exit":
                self.pytest_exit = value
                continue
            if event == "expired":
                self.worker_expired = True
                continue
            if event == "result":
                phase, outcome, duration = value
                if self.active == (index, phase):
                    self.phase_reported = True
                nodeid = self.collection["nodeids"][index]
                self.durations[nodeid] = self.durations.get(nodeid, 0.0) + duration
                if outcome == "failed":
                    self.failures.append(self.describe(index, phase))
                continue
            if event == "setup":
                self.entered.add(index)
                self.started = value
                self.maxfail = self.collection["maxfail"]
            elif event == "collection":
                self.started, self.maxfail, self.module_nodeid = value
            self.active = None if event == "finished" else (index, event)
            self.phase_reported = False

    def is_set(self) -> bool:
        self.refresh()
        if self.active is None:
            return False
        limit = self.collection_seconds if self.active[1] == "collection" else self.seconds
        return limit is not None and time.monotonic() - self.started >= limit

    def resume_remaining(self, crash_exit: int | None, targets: list[str]) -> bool:
        """Exclude the interrupted collector or case before restarting the worker."""
        assert self.active is not None
        case = self.describe(*self.active)
        if case["phase"] == "collection":
            file = case["nodeid"]
            cause = {"reason": "timed_out"} if crash_exit is None else {"reason": "worker_exit", "exit_code": crash_exit}
            self.collection_interruptions.append({"file": file, **cause})
            if file not in targets:
                return False  # Never retry an implicit target that cannot be removed from the invocation.
            targets.remove(file)
            self.omitted.add(self.module_nodeid)  # --rootdir can make the node ID differ from the target path.
        elif crash_exit is None:
            self.timeouts.append(case)
        else:
            self.crashes.append({**case, "exit_code": crash_exit})
        self.refresh()  # The tree is now stopped. Account for any last transitions.
        self.stream.truncate(self.stream.tell())  # Discard an unterminated final record before another writer appends.
        self.active = None
        self.worker_expired = False
        self.pytest_exit = None
        failures = len(self.timeouts) + len(self.failures) + len(self.crashes) + len(self.collection_interruptions)
        if not targets or (self.maxfail and failures >= self.maxfail):
            return False
        if self.entered and all(i in self.entered or node.partition("::")[0] in self.omitted
                                for i, node in enumerate(self.collection["nodeids"])):
            return False
        recovery = {"entered": sorted(self.entered), "omitted": sorted(self.omitted), "failures": failures}
        (self.directory / "recovery.json").write_text(json.dumps(recovery), encoding="ascii")
        return True


def stalled_pytest_case(directory: Path) -> dict[str, str] | None:
    try:
        with (directory / "events").open("rb") as events:
            watch = _CaseWatch(directory, events, None)
            watch.refresh()
            if watch.active is not None and not watch.phase_reported:
                return watch.describe(*watch.active)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return None


def _run_shard(
    repo_root: Path,
    files: Sequence[Path],
    *,
    timeout: int,
    env: dict[str, str],
    pytest_command: Sequence[str],
    case_timeout: float | None,
    collection_timeout: float | None,
    directory: Path,
) -> dict[str, Any]:
    started = time.monotonic()
    directory.mkdir()
    shutil.copyfile(Path(__file__).with_name("_promotion_pytest.py"), directory / "_blackhole_pytest_cases.py")
    command = [*pytest_command, "-q", "--durations=0", "-p", "_blackhole_pytest_cases"]
    targets = [path.relative_to(repo_root).as_posix() for path in files]
    env = dict(env, PYTHONPATH=os.pathsep.join(filter(None, (str(directory), env.get("PYTHONPATH")))),
               _BLACKHOLE_CASE_DEADLINE=str(case_timeout or ""), _BLACKHOLE_COLLECTION_DEADLINE=str(collection_timeout or ""))
    shard_expiry = None
    code, status, output = None, "timed_out", ""
    with (directory / "events").open("w+b") as events:
        watch = _CaseWatch(directory, events, case_timeout, collection_timeout)
        while (remaining := started + timeout - time.monotonic()) > 0:
            crash_exit = None
            try:
                (directory / "targets.json").write_text(json.dumps(targets), encoding="ascii")
                completed = run_captured_process(command, cwd=repo_root, env=env, timeout=remaining,
                                                 cancel_event=watch if case_timeout or collection_timeout else None)
                output = completed.stdout + completed.stderr
                watch.refresh()
                if watch.pytest_exit == completed.returncode:
                    if not (watch.crashes or watch.timeouts or watch.collection_interruptions):
                        code = completed.returncode
                        status = "passed" if code == 0 else "failed"
                        if code == 5 and (directory / "collection.json").is_file() and not watch.collection["nodeids"]:
                            status = "empty"
                    elif completed.returncode not in (0, 1):
                        code, status = completed.returncode, "error"
                    break
                if not watch.worker_expired:
                    crash_exit = completed.returncode
                    code, status = crash_exit or 1, "error"
                    if watch.active is None:
                        output += f"\nWorker exited with code {crash_exit} outside an active case before pytest completed."
                        break
            except ProcessCancelled:
                pass  # The same recovery handles a live hang and a worker that stopped at a phase boundary.
            except subprocess.TimeoutExpired as error:
                output = (error.output or "") + (error.stderr or "")
                watch.refresh()
                if watch.active is not None:
                    shard_expiry = watch.describe(*watch.active)
                break
            except (OSError, RuntimeError) as error:
                status, output = "error", f"{type(error).__name__}: {error}"
                break
            if not watch.resume_remaining(crash_exit, targets):
                break
        watch.refresh()
    file_durations, slowest_tests = _duration_profile(watch.durations) if watch.entered else parse_test_durations(output)
    return {
        "status": status, "exit_code": code, "duration_seconds": round(time.monotonic() - started, 3),
        "timed_out_cases": watch.timeouts, "crashed_cases": watch.crashes, "failed_cases": watch.failures,
        "collection_interruptions": watch.collection_interruptions,
        "active_at_shard_timeout": shard_expiry, "pytest_exit_code": watch.pytest_exit,
        "file_durations": file_durations, "slowest_tests": slowest_tests, "output_tail": output[-400:],
    }


def run_suite_shards(
    repo_root: Path,
    *,
    shard_count: int = DEFAULT_SHARD_COUNT,
    shard_timeout: int = DEFAULT_SHARD_TIMEOUT,
    case_timeout: float | None = None,
    collection_timeout: float | None = None,
    ledger_path: Path | None = None,
    resume: bool = True,
    balance: bool = True,
) -> dict[str, Any]:
    """Save each verified shard before starting the next one."""
    for name, limit in (("case_timeout", case_timeout), ("collection_timeout", collection_timeout)):
        if limit is not None and (not math.isfinite(limit) or limit <= 0):
            raise ValueError(f"{name} must be positive and finite")
    root = Path(repo_root).resolve()
    ledger_file = (root / (ledger_path or DEFAULT_LEDGER)).resolve()
    ledger = _load_ledger(ledger_file)
    pytest_command, pytest_runner = resolve_pytest_command()
    env = dict(os.environ)
    if (root / "src").is_dir():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(root / "src"), env.get("PYTHONPATH"))))
    errors = []

    def discover():
        try:
            return discover_suite(root, pytest_command=pytest_command, env=env,
                                  timeout=min(PYTEST_PREFLIGHT_TIMEOUT, shard_timeout))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
            return None

    collection = discover()
    files = list(collection.files) if collection else []

    def snapshot():
        try:
            shared, tests = suite_inputs(root, ledger_file, collection)
            runtime = interpreter_fingerprint(pytest_command[:-2], root, env, timeout=PYTEST_PREFLIGHT_TIMEOUT)
            return (shared, runtime), tests
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
            return None

    initial = snapshot() if files else None
    names = {path: path.relative_to(root).as_posix() for path in files}
    test_hashes = {names[path]: digest.hex() for path, digest in initial[1].items()} if initial else {}
    timings = ledger_file_weights(ledger) if balance else {}
    # Older ledgers recorded the basename of modules directly inside tests/.
    weights = {p: max(timings.get(name, 0.0), timings.get(p.name, 0.0) if p.parent == root / "tests" else 0.0)
               for p, name in names.items()} if timings else {}
    shards = shard_files(files, shard_count, weights=weights)
    settings = {k: v for k, v in env.items() if k.startswith("PYTEST_") or k == "PYTHONPATH"}
    # Adding a module can satisfy an optional import that previously found nothing.
    identity = [initial[0] if initial else None, sorted(test_hashes), str(root), sys.platform,
                pytest_runner, pytest_command, settings]
    if case_timeout is not None:
        identity.append(case_timeout)
    if collection_timeout is not None:
        identity.append({"collection_timeout": collection_timeout})
    context = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    execution_context = hashlib.sha256(json.dumps([context, shard_timeout, test_hashes], sort_keys=True).encode()).hexdigest()
    run_id = uuid4().hex
    records: list[dict[str, Any]] = []
    jobs = _claimed_shards(shards, files, ledger_file if initial else None)
    with tempfile.TemporaryDirectory(prefix="blackhole-suite-shards-") as overlay, closing(jobs):
        (Path(overlay) / "test-files.json").write_text(json.dumps(list(names.values())), encoding="ascii")
        env["BLACKHOLE_DURABLE_ROOT"] = overlay
        # Equal-length edits inside a bytecode timestamp tick must reach the interpreter.
        env["PYTHONPYCACHEPREFIX"] = str(Path(overlay) / "pycache")
        for index, group, last in jobs:
            key = shard_digest(root, group, contents=initial[1]) if initial else ""
            entry: dict[str, Any] = {
                "index": index, "files": len(group), "digest": key, "resumed": False, "pytest_runner": pytest_runner,
            }
            records.append(entry)
            if weights:
                entry["estimated_seconds"] = round(sum(weights[path] for path in group), 3)
            reusable = None
            if resume and initial is not None:
                previous = _load_ledger(ledger_file)["shards"].get(key)
                original = ledger["shards"].get(key)
                if isinstance(previous, dict):
                    reusable = _reusable_result(previous, original if isinstance(original, dict) else {},
                                                context, execution_context, test_hashes)
            result = None
            directory = Path(overlay) / f"shard-{index}"
            if reusable is not None:
                entry.update(reusable)
                if not last:
                    continue
            else:
                result = _run_shard(root, group, timeout=shard_timeout, env=env, pytest_command=pytest_command,
                                    case_timeout=case_timeout, collection_timeout=collection_timeout, directory=directory)
                entry.update(result)
            if (last and discover() != collection) or (initial is not None and snapshot() != initial):
                entry["status"] = "inputs_changed"
                errors.append("checkout or pytest environment changed during the suite run")
                break
            if result is not None and initial is not None:
                saved = dict(result, context=context, run_id=run_id, execution_context=execution_context)
                if result["status"] == "passed":
                    saved["test_dependencies"] = _test_dependencies(directory, test_hashes)
                    del saved["output_tail"]
                try:
                    _save_shard(ledger_file, key, saved)
                except OSError:
                    entry["ledger_error"] = "could not persist shard result"
    report: dict[str, Any] = {
        "shards_total": len(shards),
        "shards_passed": sum(1 for record in records if record["status"] == "passed"),
        "shards_empty": sum(1 for record in records if record["status"] == "empty"),
        "shards_failed": sum(1 for record in records if record["status"] in ("failed", "error", "inputs_changed")),
        "shards_timed_out": sum(1 for record in records if record["status"] == "timed_out"),
        "shards_resumed": sum(1 for record in records if record["resumed"]),
        "balanced": bool(weights),
        "pytest_runner": pytest_runner,
        "duration_seconds": round(sum(float(record.get("duration_seconds") or 0) for record in records), 3),
        "ledger_path": str(ledger_file),
        "shards": sorted(records, key=lambda row: row["index"]),
        "shards_shared": sum(1 for row in records if row.get("shared")),
    }
    if errors:
        report["input_errors"] = errors
    report["ok"] = bool(report["shards_passed"]) and all(record["status"] in {"passed", "empty"} for record in records)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the unit suite in bounded, resumable shards.")
    parser.add_argument("--repo", default=".", help="repository root for pytest discovery")
    parser.add_argument("--replay-promotion", type=Path, metavar="RECEIPT_OR_BUNDLE",
                        help="replay a promotion receipt or a portable Unbound rejection bundle")
    replay_mode = parser.add_mutually_exclusive_group()
    replay_mode.add_argument("--export-replay-bundle", type=Path, metavar="FILE",
                             help="write an incremental Git bundle for a reviewer with the recorded baseline")
    replay_mode.add_argument("--run-deferred", action="store_true",
                             help="run unstarted pytest and Ruff checks from a rejected turn on its candidate tree")
    replay_mode.add_argument("--isolate-pytest-modules", metavar="NODEID", default="",
                             help="reduce a reproduced Unbound test failure to its necessary pytest modules")
    replay_mode.add_argument("--isolate-pytest-order", metavar="NODEID", default="",
                             help="find the preceding tests or validation commands needed to reproduce an archived failure")
    replay_mode.add_argument("--isolate-changes", metavar="NODEID", default="",
                             help="find the file changes sufficient to reproduce an archived pytest failure")
    replay_mode.add_argument("--verify-pytest-repair", metavar="COMMIT", default="",
                             help="verify a commit against each failed pytest command in a rejected turn")
    replay_mode.add_argument("--verify-behavior-repair", metavar="COMMIT", default="",
                             help="verify a repair commit with the acceptance probe from a rejected turn")
    replay_mode.add_argument("--write-ruff-patch", metavar="FILE", type=Path,
                             help="export a Ruff fix after replaying the rejected candidate's recorded health checks")
    parser.add_argument("--unsafe-fixes", action="store_true",
                        help="include Ruff's unsafe fixes when preparing a repair patch")
    parser.add_argument("--shards", type=int, default=DEFAULT_SHARD_COUNT, help="number of shards")
    parser.add_argument("--shard-timeout", type=int, default=DEFAULT_SHARD_TIMEOUT, help="per-shard timeout in seconds")
    parser.add_argument("--case-timeout", type=float, default=os.environ.get("BLACKHOLE_PYTEST_CASE_TIMEOUT"),
                        help="stop a stalled serial pytest case and run remaining cases within the shard deadline")
    parser.add_argument("--collection-timeout", type=float, default=os.environ.get("BLACKHOLE_PYTEST_COLLECTION_TIMEOUT"),
                        help="stop a stalled serial file or class collector and run the remaining modules")
    parser.add_argument("--ledger", default="", help="ledger path; defaults to artifacts/suite-shards-ledger.json")
    parser.add_argument("--no-resume", action="store_true", help="re-run shards even when the ledger is green")
    parser.add_argument("--no-balance", action="store_true", help="pack round-robin and ignore duration profiles")
    args = parser.parse_args(argv)
    replay_options = dict(isolate_node=args.isolate_pytest_modules, order_node=args.isolate_pytest_order,
                          repair_commit=args.verify_pytest_repair, behavior_repair=args.verify_behavior_repair,
                          change_node=args.isolate_changes, run_deferred=args.run_deferred,
                          export_bundle=args.export_replay_bundle, ruff_patch=args.write_ruff_patch,
                          unsafe_fixes=args.unsafe_fixes)
    if args.replay_promotion is not None:
        from blackhole_agent.promotion_replay import replay_promotion

        report = replay_promotion(Path(args.repo), args.replay_promotion, timeout=args.shard_timeout, **replay_options)
    else:
        if any(replay_options.values()):
            parser.error("replay modes require --replay-promotion")
        for name in ("case_timeout", "collection_timeout"):
            limit = getattr(args, name)
            if limit is not None and (not math.isfinite(limit) or limit <= 0):
                parser.error(f"--{name.replace('_', '-')} must be positive and finite")
        report = run_suite_shards(Path(args.repo), shard_count=args.shards, shard_timeout=args.shard_timeout,
                                  case_timeout=args.case_timeout, collection_timeout=args.collection_timeout,
                                  ledger_path=Path(args.ledger) if args.ledger else None,
                                  resume=not args.no_resume, balance=not args.no_balance)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
