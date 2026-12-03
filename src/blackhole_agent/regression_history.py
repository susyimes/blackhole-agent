"""Locate the start of the current failure on the first-parent release line.

Each scheduled pass can spend 24 new probes per investigation. The previous
clean report supplies confirmed observations for commits still on that line.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

from blackhole_agent.acceptance_sweep import run_probe
from blackhole_agent.behavior_acceptance import historical_snapshot, read_probe
from blackhole_agent.validation_env import interpreter_fingerprint

MAX_HISTORY_SAMPLES = 24


def replay_scope(*inputs: Any) -> str:
    """Identify the interpreter, environment and explicit inputs to a replay."""
    context = [*inputs, sys.executable, sys.version, sorted(os.environ.items())]
    return hashlib.sha256(json.dumps(context, ensure_ascii=True).encode("ascii")).hexdigest()


def _git(repo: Path, *args: str, timeout: float = 30) -> bytes:
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=repo, stderr=subprocess.PIPE, timeout=timeout)


def history_environment(repo: Path, deadline: float) -> str | None:
    """Fingerprint ambient dependencies and the Git settings that affect snapshot bytes."""
    def remaining() -> float:
        return max(0, min(30, deadline - time.monotonic()))

    def git(*args: str) -> bytes:
        return _git(repo, *args, timeout=remaining())

    try:
        python = interpreter_fingerprint([sys.executable, "-I", "-B", "-X", "utf8"], repo,
                                         dict(os.environ), timeout=remaining())
        config = git("config", "--null", "--get-regexp", r"^(core|filter)\.")
        replace_refs = os.getenv("GIT_REPLACE_REF_BASE") or "refs/replace/"
        replacements = git("for-each-ref", "--format=%(refname) %(objectname)", replace_refs)
        attributes = [git("rev-parse", "--path-format=absolute", "--git-path", "info/attributes")]
        for variable in ("GIT_ATTR_GLOBAL", "GIT_ATTR_SYSTEM"):
            try:
                attributes.append(git("var", variable))
            except subprocess.CalledProcessError as error:
                if error.returncode != 1 or error.stderr:
                    raise
        digests = []
        for location in attributes:
            for name in location.splitlines():
                path = Path(os.fsdecode(name))
                digests.append(hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
        return replay_scope(str(repo), python, hashlib.sha256(config + b"\0" + replacements).hexdigest(), digests)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None  # A fresh investigation can still run without reusable evidence.


def checkout_state(repo: Path, output: Path) -> tuple[str, bool]:
    """Read HEAD and cleanliness together. Hygiene's own output cannot dirty a release."""
    if not (repo / ".git").exists():
        return "", False
    paths = ["."]
    repo, output = repo.resolve(), output.resolve()
    if output.is_relative_to(repo):
        paths.append(":(top,exclude,literal)" + output.relative_to(repo).as_posix())
    try:
        rows = _git(repo, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal", "--", *paths)
    except (OSError, subprocess.SubprocessError):
        return "", False
    entries = rows.split(b"\0")
    prefix = b"# branch.oid "
    oid = next((row.removeprefix(prefix) for row in entries if row.startswith(prefix)), b"")
    if not oid or oid == b"(initial)":
        return "", False
    return oid.decode("ascii"), all(not row or row.startswith(b"# ") for row in entries)


def crash_signature(row: dict[str, Any]) -> tuple[int, str] | None:
    diagnostic = row.get("stderr_tail", "").strip()
    if row["status"] == "crashed" and diagnostic:
        return row["exit_code"], diagnostic.splitlines()[-1]
    return None


def _confirmed(sample: Any, crash: tuple[int, str] | None) -> bool:
    if not isinstance(sample, dict) or type(sample.get("passed")) is not bool or sample.get("error"):
        return False
    if crash and not sample["passed"]:
        return (sample.get("exit_code"), sample.get("diagnostic")) == crash
    return bool(sample.get("observed"))


def bisect_regression(
    repo: Path, probe: str | Path, good: str, bad: str, *, timeout: int = 120, deadline: float | None = None,
    crash: tuple[int, str] | None = None, previous: dict | None = None, environment: str | None = None,
) -> dict[str, Any]:
    """Find the newest green-to-failing transition, even if a fix went unsampled."""
    repo = repo.resolve()
    samples: dict[str, dict[str, Any]] = {}
    result: dict[str, Any] = {"samples": samples, "first_bad": None}
    deadline = float("inf") if deadline is None else deadline
    prior = {}
    if isinstance(previous, dict) and previous.get("status") in ("budget_exhausted", "ambiguous", "located"):
        checkpoint = previous.get("continuation", previous)
        if isinstance(checkpoint, dict):
            prior = checkpoint
    if time.monotonic() >= deadline:
        # Another regression may have used this pass's shared time allowance.
        if prior.get("sample_scope"):
            result["continuation"] = {"sample_scope": prior["sample_scope"], "samples": prior.get("samples", {})}
        return {**result, "status": "budget_exhausted"}
    try:
        source, required, shared = read_probe(repo, probe)
        result["probe_sha256"] = hashlib.sha256(source).hexdigest()
        good, bad = (
            _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
            for ref in (good, bad)
        )
        result.update(good_commit=good, bad_commit=bad)
        history = _git(repo, "rev-list", "--first-parent", "--reverse", "--parents", f"{good}..{bad}").splitlines()
        if good != bad and (not history or history[0].split()[1:2] != [good.encode()]):
            return {**result, "status": "not_first_parent"}
        commits = [good, *(row.split()[0].decode() for row in history)]
        paths = list(dict.fromkeys([*required, *shared]))
        if environment:
            scope = replay_scope(environment, Path(probe).name, good, result["probe_sha256"],
                                 required, shared, timeout, crash)
            result["sample_scope"] = scope
            saved = prior.get("samples")
            if prior.get("sample_scope") == scope and isinstance(saved, dict):
                samples.update((rev, saved[rev]) for rev in commits if _confirmed(saved.get(rev), crash))
        reused = len(samples)
        result["prior_samples"] = reused

        def observe(index: int) -> bool | None:
            revision = commits[index]
            if revision in samples:
                return samples[revision].get("passed")
            try:
                with tempfile.TemporaryDirectory(prefix="blackhole-release-") as directory:
                    scratch = Path(directory).resolve()
                    tree = scratch / "release"
                    historical_snapshot(repo, revision, paths, tree)
                    for name in required:
                        if not (tree / name).exists():
                            raise ValueError(f"missing replay input: {name}")
                    script = tree / "tests" / "acceptance" / Path(probe).name
                    script.parent.mkdir(parents=True, exist_ok=True)
                    script.write_bytes(source)
                    budget = min(timeout, max(0, deadline - time.monotonic()))
                    env = {**os.environ, "BLACKHOLE_DURABLE_ROOT": str(scratch / "durable")}
                    row = run_probe(script, timeout=budget, env=env)
                    if crash is not None and crash_signature(row) == crash:
                        samples[revision] = {"passed": False, "exit_code": crash[0], "diagnostic": crash[1]}
                    elif row["status"] == "met" or (crash is None and row["status"] == "unmet"):
                        samples[revision] = {"passed": row["passed"], "observed": row["observed"]}
                    else:
                        raise ValueError(f"{row['error'] or row['status']} {row.get('stderr_tail', '')}".strip())
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                samples[revision] = {"error": str(exc)}
            return samples[revision].get("passed")

        lo, hi = 0, len(commits) - 1
        for endpoint, index, expected in (("bad", hi, False), ("good", lo, True)):
            if time.monotonic() >= deadline:
                return {**result, "status": "budget_exhausted"}
            passed = observe(index)
            if passed is not expected:
                if passed is None and time.monotonic() >= deadline:
                    return {**result, "status": "budget_exhausted"}
                reason = {None: "untestable", True: "passed", False: "failed"}[passed]
                return {**result, "status": f"{endpoint}_endpoint_{reason}"}
        # A path-limited first-parent walk identifies changes to the replayed bytes, including
        # ancestor attributes that can change checkout bytes without changing a recorded blob.
        attributes = {(parent / ".gitattributes").as_posix() for path in paths for parent in PurePosixPath(path).parents}
        changed = set(commits)
        if hi > 1:
            with suppress(subprocess.SubprocessError):
                changes = _git(repo, "--literal-pathspecs", "rev-list", "--first-parent", "--full-history",
                               f"{good}..{bad}", "--", *sorted(set(paths) | attributes),
                               timeout=min(30, max(0, deadline - time.monotonic())))
                changed = set(changes.decode().splitlines())

        status = "ambiguous"
        sampled = bad_sample = bad
        passed = False
        for index in range(hi - 1, lo, -1):
            needs_probe = commits[index + 1] in changed or passed is None
            if time.monotonic() >= deadline or (
                needs_probe and commits[index] not in samples and len(samples) - reused >= MAX_HISTORY_SAMPLES
            ):
                status = "budget_exhausted"
                break
            if needs_probe:
                sampled, passed = commits[index], observe(index)
            if passed is True:
                lo = index
                break
            if passed is False and index + 1 == hi:
                hi, bad_sample = index, sampled
        result.update(last_good=commits[lo], candidates=commits[lo + 1:hi + 1])
        if hi == lo + 1:
            return {**result, "status": "located", "first_bad": commits[hi], "first_bad_replayed_at": bad_sample}
        return {**result, "status": status}
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return {**result, "status": "unavailable", "error": str(exc)}
