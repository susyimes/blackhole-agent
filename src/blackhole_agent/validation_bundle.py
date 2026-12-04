"""Transport the dependencies uv used for a locked validation build."""

import hashlib
import json
import os
import shutil
import stat
import sysconfig
import tempfile
import time
from pathlib import Path

from blackhole_agent.file_guard import file_guard
from blackhole_agent.process_capture import run_captured_process
from blackhole_agent.suite_inputs import file_digest, inputs_digest


BUNDLE_ENV = "BLACKHOLE_VALIDATION_BUNDLE"


def _inputs(project: Path) -> dict[str, str]:
    return {name: hashlib.sha256((project / name).read_bytes()).hexdigest() for name in ("pyproject.toml", "uv.lock")}


def _copy_cache(source: Path, destination: Path) -> str:
    """Copy regular files and rebase uv's internal archive links onto the new cache."""
    info = source.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Expected a local validation cache directory: {source}")
    source = source.resolve(strict=True)
    if destination.resolve().is_relative_to(source):
        raise ValueError("The validation cache and its copy must be separate")
    entries = []

    def visit(directory: Path) -> None:
        relative = directory.relative_to(source)
        (destination / relative).mkdir()
        for path in directory.iterdir():
            name = relative / path.name
            copied = destination / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                target = path.resolve(strict=True)
                local = target.relative_to(source)
                copied.symlink_to(os.path.relpath(destination / local, copied.parent), target_is_directory=target.is_dir())
                value = b"L" + os.fsencode(local.as_posix())
            elif getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f"Unsupported cache reparse point: {name}")
            elif stat.S_ISDIR(info.st_mode):
                visit(path)
                value = b"D"
            elif stat.S_ISREG(info.st_mode):
                shutil.copy2(path, copied)
                value = b"F" + file_digest(copied)
            else:
                raise ValueError(f"Unsupported cache entry: {name}")
            entries.append((os.fsencode(name.as_posix()), value))

    visit(source)
    return inputs_digest(entries)


def export_bundle(project: Path, destination: Path, *, timeout: float = 600) -> dict:
    from blackhole_agent.validation_env import DEV_EXTRA, validation_process_env, venv_python

    project, destination = project.resolve(), destination.absolute()
    inputs = _inputs(project)
    if os.path.lexists(destination):
        raise FileExistsError(f"Bundle destination already exists: {destination}")
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="bh-uv-") as work:
        root = Path(work).resolve()
        cache = root / "cache"
        env = validation_process_env(project, for_sync=True)
        env.update(UV_PROJECT_ENVIRONMENT=str(root / ".venv"), VIRTUAL_ENV=str(root / ".venv"),
                   UV_CACHE_DIR=str(cache), UV_NO_CACHE="false", UV_LINK_MODE="copy")

        def uv(*args: str) -> str:
            result = run_captured_process(["uv", *args, "--cache-dir", str(cache)], cwd=project,
                                          env=env, timeout=deadline - time.monotonic())
            if result.returncode:
                raise ValueError((result.stderr or result.stdout).strip()[-1800:] or f"uv exited {result.returncode}")
            return result.stdout

        uv("sync", "--locked", "--extra", DEV_EXTRA)
        # Editable wheels can point to the exporting checkout. Keep their build requirements
        # and let uv build new editables at the destination, even when its source has changed.
        editable = json.loads(uv("pip", "list", "--editable", "--format", "json", "--python", str(venv_python(root))))
        if editable:
            uv("cache", "clean", *(package["name"] for package in editable))
        uv("cache", "prune")
        if _inputs(project) != inputs:
            raise ValueError("Project or lockfile changed during the validation build")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
            bundle = Path(stage) / "bundle"
            bundle.mkdir()
            manifest = {"version": 1, "inputs": inputs, "platform": sysconfig.get_platform(),
                        "cache_sha256": _copy_cache(cache, bundle / "cache")}
            (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            with file_guard(destination):
                if os.path.lexists(destination):
                    raise FileExistsError(f"Bundle destination already exists: {destination}")
                bundle.rename(destination)
    return {"ok": True, "bundle": str(destination), **manifest}


def restore_cache(project: Path, bundle: Path, scratch: Path) -> dict[str, str]:
    """Check the inputs and verify a private, writable cache before starting uv."""
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    if not isinstance(manifest, dict) or manifest.get("version") != 1 or manifest.get("platform") != sysconfig.get_platform():
        raise ValueError("Incompatible validation bundle format or platform")
    if manifest.get("inputs") != _inputs(project):
        raise ValueError("Validation bundle does not match pyproject.toml and uv.lock")
    if scratch.resolve().is_relative_to(bundle.resolve()):
        raise ValueError("The private cache must be outside the validation bundle")
    private = Path(tempfile.mkdtemp(dir=scratch.resolve(), prefix="uv-"))
    cache = private / "cache"
    try:
        if _copy_cache(bundle / "cache", cache) != manifest.get("cache_sha256"):
            raise ValueError("Validation bundle cache content changed")
    except (OSError, RuntimeError, ValueError):
        shutil.rmtree(private)
        raise
    return {"UV_OFFLINE": "true", "UV_PYTHON_DOWNLOADS": "never", "UV_CACHE_DIR": str(cache),
            "UV_NO_CACHE": "false", "UV_LINK_MODE": "copy", "UV_NO_SYNC": "false"}
