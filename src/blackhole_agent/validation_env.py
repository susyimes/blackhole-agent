"""Prepare the mission worktree's Python tools for validation and replay.

Repair targets its .venv and syncs against uv.lock when present. Replayed
commands can select a different import path or uv project explicitly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any, BinaryIO, Callable, Sequence

from blackhole_agent.durable_state import OVERLAY_ENV
from blackhole_agent.process_capture import run_captured_process
from blackhole_agent.validation_bundle import BUNDLE_ENV, export_bundle, restore_cache

DEV_EXTRA = "dev"
# importable module names provided by the dev extra (pyyaml imports as yaml)
DEV_TOOL_MODULES: tuple[str, ...] = ("pytest", "ruff", "yaml")
DEV_TOOL_EXECUTABLES: tuple[str, ...] = ("pytest", "ruff")
SYNC_TIMEOUT_SECONDS = 600
CommandRunner = Callable[..., Any]


_INTERPRETER_IDENTITY = """
import hashlib
import json
import sys
from importlib.metadata import distributions
from pathlib import PurePath

prefix = PurePath(sys.prefix)

def location(path):
    # uv may create a new empty launcher prefix for each invocation.
    value = PurePath(path)
    return ("prefix", str(value.relative_to(prefix))) if value.is_relative_to(prefix) else ("external", path)

fields = ("METADATA", "PKG-INFO", "RECORD", "entry_points.txt", "direct_url.json")
installed = sorted(
    (location(str(dist.locate_file(""))), *(dist.read_text(field) or "" for field in fields))
    for dist in distributions()
)
identity = (location(sys.executable), sys.base_prefix, sys.version, sys.flags, list(map(location, sys.path)), installed)
print(hashlib.sha256(json.dumps(identity).encode("ascii")).hexdigest())
"""


def interpreter_fingerprint(command: Sequence[str], root: Path, env: dict[str, str], *, timeout: float) -> str:
    """Identify the packages and interpreter selected by the actual launcher."""
    result = run_captured_process([*command, "-c", _INTERPRETER_IDENTITY], cwd=root, env=env, timeout=timeout)
    fingerprint = result.stdout.strip().rpartition("\n")[2]
    if result.returncode or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
        raise ValueError("could not observe the selected Python environment")
    return fingerprint


def venv_python(repo_path: Path) -> Path:
    """Return the project venv interpreter path for this platform."""
    if os.name == "nt":
        return Path(repo_path) / ".venv" / "Scripts" / "python.exe"
    return Path(repo_path) / ".venv" / "bin" / "python"


def diagnostic_tail(stream: BinaryIO) -> str:
    stream.seek(max(0, stream.seek(0, os.SEEK_END) - 2000))
    return stream.read().decode("utf-8", "replace")


def run_python_observer(
    worker: Path, output: Path, request: dict, *, cwd: Path, python: Path | None,
    timeout: float, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a checkout observer with its own interpreter or the host's installed libraries."""
    command = [str(python or sys.executable), "-I"]
    if python is None:
        # Exclude editable .pth files that could import another checkout. On Python
        # 3.10–3.13 the worker must also restore the original venv prefixes after -S.
        command.append("-S")
        libraries = [sysconfig.get_path("purelib"), sysconfig.get_path("platlib"),
                     *(p for p in sys.path if Path(p).name in {"site-packages", "dist-packages"})]
        request = dict(request, prefix=sys.prefix, exec_prefix=sys.exec_prefix, libraries=list(dict.fromkeys(libraries)))
    return run_captured_process([*command, str(worker.resolve()), str(output.resolve())], input=json.dumps(request),
                                cwd=cwd, env=env, timeout=timeout, read_output=diagnostic_tail)


def sync_locked_environment(
    project: Path, scratch: Path, env: dict[str, str], timeout: float,
    *, options: tuple[str, ...] = (), purpose: str = "locked probe",
) -> Path:
    """Install a snapshot's dependencies in a private environment and activate it for children."""
    for name in ("pyproject.toml", "uv.lock"):
        if not (project / name).is_file():
            raise RuntimeError(f"{purpose} setup missing {name}")
    for key in ("PYTHONHOME", "PYTHONPATH", "UV_PROJECT", "UV_WORKING_DIR"):
        env.pop(key, None)
    if bundle := env.get(BUNDLE_ENV):
        env.update(restore_cache(project, Path(bundle), scratch))
    python = venv_python(scratch)
    env["UV_PROJECT_ENVIRONMENT"] = env["VIRTUAL_ENV"] = str(scratch / ".venv")
    setup = run_captured_process(["uv", "sync", "--locked", "--no-install-project", *options], cwd=project,
                                 env=env, timeout=timeout)
    if setup.returncode or not python.is_file():
        detail = (setup.stderr or setup.stdout).strip()[-1800:]
        raise RuntimeError(f"{purpose} setup failed: {detail or 'Python was not installed'}")
    env["PATH"] = os.pathsep.join((str(python.parent), env.get("PATH", os.defpath)))
    return python


def validation_process_env(
    workspace: Path, overrides: dict[str, str] | None = None, *, for_sync: bool = False,
    cache_env: dict[str, str] | None = None, durable_root: Path | None = None,
) -> dict[str, str]:
    """Activate the workspace toolchain in the child. Explicit command assignments win."""
    root = workspace.resolve()
    python = venv_python(root)
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    if for_sync or python.is_file() or (root / "pyproject.toml").is_file():
        for key in ("PYTHONPATH", "UV_PROJECT", "UV_WORKING_DIR", "UV_PROJECT_ENVIRONMENT"):
            env.pop(key, None)
        env["VIRTUAL_ENV"] = str(root / ".venv")
        if for_sync:
            # Use the controller's uv to bootstrap this target. Nested uv commands select their own project.
            env["UV_PROJECT_ENVIRONMENT"] = env["VIRTUAL_ENV"]
        else:
            env["PATH"] = os.pathsep.join((str(python.parent), env.get("PATH", os.defpath)))
    if cache_env:
        env.update(cache_env)
    if durable_root is not None:
        env[OVERLAY_ENV] = str(durable_root)
    if overrides:
        env.update({key.upper() if os.name == "nt" else key: value for key, value in overrides.items()})
    return env


def _missing_modules(repo_path: Path, command_runner: CommandRunner) -> tuple[str, ...] | None:
    """Return None for an absent interpreter, otherwise its missing dev imports."""
    interpreter = venv_python(repo_path.resolve())
    if not interpreter.is_file():
        return None
    probe = (
        "import importlib.util, json; "
        f"print(json.dumps([m for m in {list(DEV_TOOL_MODULES)!r} "
        "if importlib.util.find_spec(m) is None]))"
    )
    try:
        completed = command_runner(
            [str(interpreter), "-I", "-c", probe], cwd=repo_path, capture_output=True, text=True, timeout=60,
        )
        if completed.returncode == 0:
            missing = json.loads(completed.stdout)
            if isinstance(missing, list) and all(name in DEV_TOOL_MODULES for name in missing):
                return tuple(missing)
    except Exception:
        pass
    return DEV_TOOL_MODULES


def _foreign_fallbacks(repo_path: Path, missing: tuple[str, ...]) -> tuple[str, ...]:
    """Return missing tools that a bare ``uv run`` would resolve on PATH."""

    venv_root = (Path(repo_path) / ".venv").resolve()
    fallbacks: list[str] = []
    for name in DEV_TOOL_EXECUTABLES:
        if name not in missing:
            continue
        resolved = shutil.which(name)
        if not resolved:
            continue
        try:
            if venv_root not in Path(resolved).resolve().parents:
                fallbacks.append(name)
        except OSError:
            fallbacks.append(name)
    return tuple(fallbacks)


def validation_environment_report(
    repo_path: Path,
    *,
    command_runner: CommandRunner = subprocess.run,
) -> dict[str, Any]:
    """Inspect the workspace venv for hermetic dev tooling."""

    repo_path = Path(repo_path)
    locked = ["--locked"] if (repo_path / "uv.lock").is_file() else []
    missing = _missing_modules(repo_path, command_runner)
    venv_present = missing is not None
    missing = missing if missing is not None else DEV_TOOL_MODULES
    return {
        "ok": venv_present and not missing,
        "venv_present": venv_present,
        "venv_python": str(venv_python(repo_path)),
        "missing_tools": list(missing),
        "foreign_path_fallback": list(_foreign_fallbacks(repo_path, missing)) if missing else [],
        "sync_command": ["uv", "sync", *locked, "--extra", DEV_EXTRA],
    }


def ensure_validation_environment(
    repo_path: Path,
    *,
    command_runner: CommandRunner = subprocess.run,
    timeout: int = SYNC_TIMEOUT_SECONDS,
    bundle: Path | None = None,
    cache_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Check locked dependencies even when the dev modules are already importable."""
    repo_path = Path(repo_path)
    before = validation_environment_report(repo_path, command_runner=command_runner)
    before["repaired"] = False
    configured = bundle or os.environ.get(BUNDLE_ENV)
    if before["ok"] and "--locked" not in before["sync_command"] and not configured:
        return before
    try:
        with ExitStack() as resources:
            if configured and cache_env is None:
                scratch = resources.enter_context(tempfile.TemporaryDirectory(prefix="bh-uv-"))
                cache_env = restore_cache(repo_path, Path(configured), Path(scratch))
            completed = command_runner(
                before["sync_command"], cwd=repo_path, env=validation_process_env(repo_path, cache_env=cache_env, for_sync=True),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
    except Exception as error:
        return {**before, "ok": False, "sync_error": str(error)}
    if completed.returncode:
        detail = (completed.stderr or "").strip()[-1200:]
        return {**before, "ok": False, "sync_exit_code": completed.returncode,
                "sync_error": detail or f"uv sync exited {completed.returncode}"}
    after = validation_environment_report(repo_path, command_runner=command_runner)
    after.update(
        repaired=after["ok"] and not before["ok"], sync_exit_code=completed.returncode,
        missing_before=before["missing_tools"], foreign_path_fallback_before=before["foreign_path_fallback"],
    )
    return after


def main(argv: list[str] | None = None) -> int:
    """CLI: repair (or inspect) a workspace validation environment."""

    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo_path", nargs="?", default=".")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="inspect the environment without syncing")
    mode.add_argument("--export-bundle", type=Path, metavar="DIR", help="capture a locked validation build for offline use")
    mode.add_argument("--from-bundle", type=Path, metavar="DIR", help="build this checkout offline using a captured bundle")
    parser.add_argument("--run", nargs=argparse.REMAINDER, metavar="ARG",
                        help="with --from-bundle, run a command in the locked dev environment and return its exit code")
    args = parser.parse_args(argv)
    project = Path(args.repo_path).resolve()
    if args.run is not None and not (args.run and args.from_bundle):
        parser.error("--run needs --from-bundle DIR and a command")
    try:
        if args.run:
            with tempfile.TemporaryDirectory(prefix="bh-uv-") as scratch:
                settings = restore_cache(project, args.from_bundle, Path(scratch))
                # The supervisor supplies a separate environment for its post-merge check.
                env = {**os.environ, **settings}
                for key in ("PYTHONHOME", "PYTHONPATH", "UV_PROJECT", "UV_WORKING_DIR"):
                    env.pop(key, None)
                command = ["uv", "run", "--project", str(project), "--locked", "--extra", DEV_EXTRA, "--", *args.run]
                return subprocess.run(command, cwd=project, env=env).returncode
        if args.export_bundle:
            report = export_bundle(project, args.export_bundle)
        elif args.check:
            report = validation_environment_report(project)
        else:
            report = ensure_validation_environment(project, bundle=args.from_bundle)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        report = {"ok": False, "error": str(error)}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
