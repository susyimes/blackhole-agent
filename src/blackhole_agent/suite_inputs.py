"""Discover the configured pytest suite and fingerprint its working inputs."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple, Sequence

from blackhole_agent.process_capture import run_captured_process


_CACHE_DIRS = {".git", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".venv", "__pycache__"}
PYTEST_PREFLIGHT_TIMEOUT = 60


class SuiteCollection(NamedTuple):
    files: tuple[Path, ...]
    configs: tuple[Path, ...]


def _locked_pytest_spec() -> str:
    try:
        text = (Path(__file__).resolve().parents[2] / "uv.lock").read_text(encoding="utf-8", errors="replace")
    except (OSError, IndexError):
        return "pytest"
    match = re.search(r'(?ms)^\[\[package\]\]\s*^name = "pytest"\s*^version = "([^"]+)"', text)
    return f"pytest=={match.group(1)}" if match else "pytest"


def resolve_pytest_command() -> tuple[list[str], str]:
    """Prefer ambient pytest, falling back to uv for a bare mission venv."""
    ambient = [sys.executable, "-m", "pytest"]
    try:
        check = subprocess.run(
            [sys.executable, "-c", "import pytest"], capture_output=True, timeout=PYTEST_PREFLIGHT_TIMEOUT,
        )
        if check.returncode == 0:
            return ambient, "ambient"
    except (OSError, subprocess.SubprocessError):
        pass
    uv = shutil.which("uv")
    if uv is None:
        return ambient, "ambient-missing-pytest"
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    launcher = [uv, "run", "--python", version, "--with", _locked_pytest_spec(), "--no-project"]
    return [*launcher, "--", "python", "-m", "pytest"], "uv-ephemeral"


def discover_suite(root: Path, *, pytest_command: Sequence[str] | None = None, env: dict[str, str] | None = None,
                   timeout: float = PYTEST_PREFLIGHT_TIMEOUT) -> SuiteCollection:
    root = root.resolve()
    launcher = (pytest_command or resolve_pytest_command()[0])[:-2]
    with tempfile.TemporaryDirectory(prefix="blackhole-pytest-discovery-") as scratch:
        manifest = Path(scratch) / "files.json"
        discovery_env = dict(os.environ if env is None else env, BLACKHOLE_DURABLE_ROOT=scratch,
                             PYTHONPYCACHEPREFIX=str(Path(scratch) / "pycache"))
        worker = Path(__file__).with_name("_suite_discovery.py")
        result = run_captured_process([*launcher, str(worker), str(manifest)], cwd=root, env=discovery_env, timeout=timeout)
        if result.returncode or not manifest.is_file():
            raise ValueError(f"pytest discovery failed ({result.returncode}): {(result.stdout + result.stderr)[-1600:]}")
        receipt = json.loads(manifest.read_bytes())
        return SuiteCollection(tuple(root / name for name in receipt["files"]), tuple(map(Path, receipt["configs"])))


def list_test_files(repo_root: Path) -> list[Path]:
    return list(discover_suite(Path(repo_root)).files)


def _walk_error(error: OSError) -> None:
    raise error


def _project_files(root: Path) -> Iterator[Path]:
    if (root / ".git").exists():
        overrides = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}
        names = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
            cwd=root, env={k: v for k, v in os.environ.items() if k not in overrides},
            stderr=subprocess.PIPE, timeout=30,
        )
        yield from (Path(os.fsdecode(name)) for name in names.split(b"\0") if name)
        return
    # Standalone suites also run outside Git. Prune virtual environments and interpreter caches.
    for directory, dirs, files in os.walk(root, onerror=_walk_error):
        parent = Path(directory)
        if "pyvenv.cfg" in files:
            dirs.clear()
            continue
        dirs[:] = [name for name in dirs if name not in _CACHE_DIRS]
        for name in dirs:
            _check_directory(parent / name)
        for name in files:
            yield (parent / name).relative_to(root)


def _check_directory(path: Path) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"linked suite directory: {path}")


def file_digest(path: Path) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"unsupported suite input: {path}")
    digest = hashlib.sha256(stat.S_IMODE(info.st_mode).to_bytes(2, "big"))
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(block)
    return digest.digest()


def inputs_digest(entries: Iterable[tuple[bytes, bytes]], *, ordered: bool = False) -> str:
    digest = hashlib.sha256()
    for name, content in (entries if ordered else sorted(entries)):
        digest.update(name + b"\0" + len(content).to_bytes(2, "big") + content)
    return digest.hexdigest()


def shard_claim_directory(ledger: Path) -> Path:
    return ledger.with_name(f".{ledger.name}.claims")


def suite_inputs(root: Path, ledger: Path, collection: SuiteCollection | None = None) -> tuple[str, dict[Path, bytes]]:
    root = root.resolve()
    collection = collection or discover_suite(root)
    tests = {path: file_digest(path) for path in collection.files}
    if not tests:
        return inputs_digest(()), tests
    excluded = {ledger, ledger.with_name(ledger.name + ".guard"), *tests}
    claims = shard_claim_directory(ledger)
    # Pytest can use a local conftest or configuration file even when Git ignores it.
    paths = {path.relative_to(root) if path.is_relative_to(root) else path for path in collection.configs}
    for path in _project_files(root):
        if path.suffix in {".pyc", ".pyo"} or _CACHE_DIRS.intersection(path.parts) or root / path in excluded:
            continue
        if root / path.parent == claims and path.suffix == ".guard" and path.stem.isdecimal():
            continue
        if root / path.parent == ledger.parent and path.suffix == ".tmp" and path.name.startswith(f".{ledger.name}-"):
            continue
        paths.add(path)
    parents = {path.parent for path in paths if not path.is_absolute()} | {path.parent.relative_to(root) for path in tests}
    for parent in sorted(parents | {p for directory in parents for p in directory.parents}):
        try:
            _check_directory(root / parent)
        except (FileNotFoundError, NotADirectoryError):
            pass  # A tracked subtree can be absent from the working tree.

    def read_batch(batch: list[Path]) -> list[tuple[bytes, bytes]]:
        entries = []
        for path in batch:
            try:
                entries.append((os.fsencode(path.as_posix()), file_digest(root / path)))
            except (FileNotFoundError, NotADirectoryError):
                continue
        return entries

    # Bound outstanding I/O jobs on checkouts with tens of thousands of files.
    ordered = sorted(paths)
    batches = (ordered[i:i + 256] for i in range(0, len(ordered), 256))
    with ThreadPoolExecutor(max_workers=8) as pool:
        shared = inputs_digest(entry for batch in pool.map(read_batch, batches) for entry in batch)
    return shared, tests
