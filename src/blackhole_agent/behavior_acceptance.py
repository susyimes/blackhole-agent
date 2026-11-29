"""Run the same acceptance script against a historical checkout and working-tree bytes.

Each snapshot includes src and any files or directories declared by leading
``# replay-input: relative/path`` comments. The candidate reads tracked and
nonignored new files from the working tree. Each run gets private durable state.
``# replay-environment: uv-locked`` opts into the revision's own locked default
dependencies. Declare local dependency sources with ``# replay-input:``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from blackhole_agent.process_capture import run_captured_process
from blackhole_agent.revision_checkout import RevisionCheckout
from blackhole_agent.validation_env import venv_python

_LOCKED_ENVIRONMENT = b"# replay-environment: uv-locked"
_LOCKED_INPUTS = ("pyproject.toml", "uv.lock")

_PROBE_BOOTSTRAP = """\
import os
import runpy
import sys

source, script = map(os.path.abspath, sys.argv[1:])
# The isolated interpreter uses sys.path. Workers launched by the probe inherit PYTHONPATH.
os.environ["PYTHONPATH"] = source
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path[:0] = [source, os.path.dirname(script)]
sys.argv = [script]
sys.stdout.reconfigure(encoding="utf-8", errors="strict")
sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
runpy.run_path(script, run_name="__main__")
"""


def outcome_probe_command(implementation: Path, script: Path) -> list[str]:
    """Select the source for the isolated probe and ordinary Python workers it launches."""
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c", _PROBE_BOOTSTRAP, str(implementation), str(script)]


def _diagnostic_tail(text: str | None) -> str:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return normalized[-4000:].encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _sync_probe_environment(project: Path, scratch: Path, env: dict[str, str], timeout: float) -> Path:
    for name in _LOCKED_INPUTS:
        if not (project / name).is_file():
            raise RuntimeError(f"locked probe setup missing {name}")
    for key in ("PYTHONHOME", "PYTHONPATH", "UV_PROJECT", "UV_WORKING_DIR"):
        env.pop(key, None)
    python = venv_python(scratch)
    env["UV_PROJECT_ENVIRONMENT"] = env["VIRTUAL_ENV"] = str(scratch / ".venv")
    setup = run_captured_process(["uv", "sync", "--locked", "--no-install-project"], cwd=project,
                                 env=env, timeout=timeout)
    if setup.returncode or not python.is_file():
        detail = (setup.stderr or setup.stdout).strip()[-1800:]
        raise RuntimeError(f"locked probe setup failed: {detail or 'Python was not installed'}")
    path = env.get("PATH", os.defpath)
    env["PATH"] = os.pathsep.join((str(python.parent), path))
    return python


def execute_outcome_probe(
    implementation: Path | None,
    script: Path,
    *,
    timeout: float = 120,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Capture the foreground exit and release its process tree before returning."""
    script = Path(script)
    command = [sys.executable, str(script)] if implementation is None else outcome_probe_command(implementation, script)
    if timeout <= 0:
        raise subprocess.TimeoutExpired(command, timeout)
    with ExitStack() as resources:
        if implementation is not None and _LOCKED_ENVIRONMENT in _probe_headers(script.read_bytes()):
            deadline = time.monotonic() + timeout
            scratch = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="blackhole-probe-env-")))
            env = dict(os.environ if env is None else env)
            command[0] = str(_sync_probe_environment(Path(implementation).parent, scratch, env, timeout))
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
        completed = run_captured_process(
            command, cwd=cwd or script.parent, env=env, timeout=timeout, stdout_errors="surrogateescape",
        )
    return {"exit_code": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}


def probe_verdict(stdout: str) -> dict[str, Any] | None:
    # Frame on physical lines so literal Unicode separators inside JSON survive.
    line = stdout.rstrip(" \t\r\n").replace("\r", "\n").rpartition("\n")[2]
    try:
        line.encode("utf-8")  # Refuse undecodable bytes carried by surrogateescape.
        payload = json.loads(line)
    except ValueError:
        return None
    if isinstance(payload, dict) and type(payload.get("passed")) is bool and payload.get("observed"):
        return payload
    return None


def observe_outcome_probe(
    implementation: Path | None, script: Path, *, timeout: float,
    cwd: Path | None = None, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Admit a verdict only from a completed, successful probe. Keep diagnostics on every exit."""
    try:
        run = execute_outcome_probe(implementation, script, cwd=cwd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return {
            "status": "timed_out", "exit_code": None, "timed_out": True, "error": f"probe exceeded {timeout}s",
            "stdout_tail": _diagnostic_tail(exc.stdout), "stderr_tail": _diagnostic_tail(exc.stderr),
        }
    except (OSError, RuntimeError) as exc:
        return {"status": "invalid", "exit_code": None, "error": f"{type(exc).__name__}: {exc}",
                "stdout_tail": "", "stderr_tail": ""}
    evidence = {
        "exit_code": run["exit_code"],
        "stdout_tail": _diagnostic_tail(run["stdout"]), "stderr_tail": _diagnostic_tail(run["stderr"]),
    }
    if run["exit_code"]:
        evidence.update(status="crashed", error=f"probe crashed with exit {run['exit_code']}")
    elif (outcome := probe_verdict(run["stdout"])) is None:
        evidence.update(status="invalid", error="probe needs UTF-8 JSON with boolean passed and nonempty observed")
    else:
        evidence.update(status="met" if outcome["passed"] else "unmet", outcome=outcome)
    return evidence


def _relative_input(name: str) -> str:
    if (
        "\\" in name or ":" in name or "\x00" in name
        or any(part.casefold() in {"", ".", "..", ".git"} for part in name.split("/"))
    ):
        raise ValueError(f"unsupported replay input path: {name!r}")
    return name


def _probe_headers(source: bytes) -> Iterator[bytes]:
    for raw in source.removeprefix(b"\xef\xbb\xbf").splitlines():
        line = raw.strip()
        if line and not line.startswith(b"#"):
            break
        yield line


def _input_paths(source: bytes) -> list[str]:
    paths = ["src"]
    for line in _probe_headers(source):
        if line.startswith(b"# replay-input:"):
            paths.append(_relative_input(line.partition(b":")[2].strip().decode("utf-8")))
        elif line == _LOCKED_ENVIRONMENT:
            paths.extend(_LOCKED_INPUTS)
    return list(dict.fromkeys(paths))


def _shared_inputs(directory: Path) -> list[str]:
    manifest = directory / "replay-inputs.txt"
    if not manifest.exists():
        return []
    if manifest.resolve() != manifest:
        raise ValueError("unsupported link to replay-inputs.txt")
    lines = (line.strip() for line in manifest.read_text(encoding="utf-8").splitlines())
    return [_relative_input(line) for line in lines if line and not line.startswith("#")]


def historical_snapshot(root: Path, revision: str, paths: list[str], destination: Path) -> None:
    checkout = RevisionCheckout(root, revision, destination.parent)
    modes = checkout.modes(*paths)
    for name, mode in modes.items():
        path = destination / _relative_input(os.fsdecode(name))
        if mode not in {b"100644", b"100755"} or not path.resolve().is_relative_to(destination):
            raise ValueError(f"unsupported link/path in baseline: {os.fsdecode(name)}")
    checkout.write(destination, modes)


def read_probe(root: Path, probe_path: str | Path) -> tuple[bytes, list[str], list[str]]:
    probe = (root / probe_path).resolve()
    directory = root / "tests" / "acceptance"
    if not probe.is_relative_to(directory) or probe.suffix != ".py" or not probe.is_file():
        raise ValueError("acceptance_probe must name a Python file inside tests/acceptance")
    source = probe.read_bytes()
    return source, _input_paths(source), _shared_inputs(directory)


def _candidate_snapshot(root: Path, paths: list[str], destination: Path) -> None:
    entries = subprocess.check_output(
        ["git", "--literal-pathspecs", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths],
        cwd=root, stderr=subprocess.PIPE, timeout=60,
    )
    for raw in dict.fromkeys(entries.split(b"\0")[:-1]):
        name = _relative_input(os.fsdecode(raw))
        source = root / name
        if source.resolve() != source:
            raise ValueError(f"unsupported link/path in candidate: {name}")
        if not source.exists():
            continue  # An unstaged deletion is part of the candidate.
        if source.is_dir() and not (source / ".git").exists():
            continue  # A tracked file can be replaced by a directory of new files.
        if not source.is_file():
            raise ValueError(f"unsupported candidate file type: {name}")
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def replay_behavior_acceptance(
    workspace: Path,
    baseline_ref: str,
    probe_path: str,
    *,
    timeout: int = 120,
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "baseline_ref": baseline_ref, "probe": probe_path}
    try:
        root = workspace.resolve()
        if not baseline_ref or baseline_ref.startswith("-"):
            raise ValueError("a controller-owned baseline commit is required")
        source, required, shared = read_probe(root, probe_path)
        result["probe_sha256"] = hashlib.sha256(source).hexdigest()
        revision = subprocess.check_output(
            ["git", "rev-parse", "--verify", f"{baseline_ref}^{{commit}}"],
            cwd=root, stderr=subprocess.PIPE, timeout=30,
        ).decode("ascii").strip()
        paths = list(dict.fromkeys([*required, *shared]))
        result.update(baseline_commit=revision, required_inputs=required, shared_inputs=shared)
        with tempfile.TemporaryDirectory(prefix="blackhole-acceptance-") as directory:
            scratch = Path(directory).resolve()
            historical_snapshot(root, revision, paths, scratch / "baseline")
            _candidate_snapshot(root, paths, scratch / "candidate")
            labels = ("baseline", "candidate")
            for label in labels:
                for path in required:
                    if not (scratch / label / path).exists():
                        raise ValueError(f"{label} missing replay input: {path}")
            for label in labels:
                run_dir = scratch / f"run-{label}"
                run_dir.mkdir()
                script = run_dir / "outcome_probe.py"
                script.write_bytes(source)
                result[label] = observe_outcome_probe(
                    scratch / label / "src", script, timeout=timeout,
                    env={**os.environ, "BLACKHOLE_DURABLE_ROOT": str(run_dir / "durable")},
                )
            result["ok"] = (result["baseline"]["status"], result["candidate"]["status"]) == ("unmet", "met")
            if not result["ok"]:
                errors = [f"{label} {result[label]['error']}" for label in labels if "error" in result[label]]
                result["error"] = " | ".join(errors) or "the same probe must show baseline passed=false and candidate passed=true"
    except subprocess.CalledProcessError as exc:
        result["error"] = (exc.stderr or b"").decode("utf-8", "replace").strip()[-2000:] or str(exc)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc)
    return result
