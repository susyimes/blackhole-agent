"""Read and measure the bytes Git would check out from a commit."""

import os
import subprocess
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO


def _no_smudge(git: Callable[..., bytes]) -> list[str]:
    try:
        config = git("config", "--null", "--get-regexp", r"^filter\..*\.(smudge|process)$")
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:  # No configured checkout drivers.
            return []
        raise
    settings = {}
    for entry in config.split(b"\0")[:-1]:
        key, _, value = entry.partition(b"\n")
        settings[key] = value
    drivers = {os.fsdecode(key.rsplit(b".", 1)[0]) for key, value in settings.items() if value}
    options = []
    for driver in sorted(drivers):
        if "=" in driver:
            raise ValueError("unsupported Git filter name")
        for setting in ("process=", "smudge=", "required=true"):
            options.extend(["-c", f"{driver}.{setting}"])
    return options


def _count_bytes(source: BinaryIO) -> int:
    size = 0
    while block := source.read(1024 * 1024):
        size += len(block)
    return size


def _output_bytes(command: list[str], repo: Path, env: dict[str, str], requests: bytes | bytearray) -> int:
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb") as sink, ThreadPoolExecutor(1) as pool:
        count = pool.submit(_count_bytes, source)
        try:
            subprocess.run(command, cwd=repo, env=env, input=requests, stdout=sink, stderr=subprocess.PIPE,
                           check=True, timeout=900)
        finally:
            sink.close()
        return count.result()


def checkout_payload_bytes(repo: Path, commit: str) -> int:
    """Price a full, non-recursive worktree at a pinned commit without writing its files."""
    env = {**os.environ, "GIT_ATTR_SOURCE": commit, "GIT_NO_LAZY_FETCH": "1"}

    def read(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=repo, env=env, stderr=subprocess.PIPE, timeout=900)

    listing = read("ls-tree", "--full-tree", "-rlz", commit, "--")
    command = ["git", *_no_smudge(read), "cat-file", "--filters"]
    requests = bytearray()
    size_total = regular_files = 0
    for entry in listing.split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        mode, _, oid, size = metadata.split()
        if mode == b"160000":
            continue  # Git leaves an uninitialized submodule directory.
        if not size.isdigit():  # ls-tree reports BAD for a missing blob.
            raise ValueError(f"Git blob {oid.decode()} unavailable for {os.fsdecode(name)}")
        if mode == b"120000":
            size_total += int(size)  # core.symlinks=false writes the literal link text.
        elif name[:1].isspace():
            # Batch input strips leading whitespace from the path. --path preserves it verbatim.
            size_total += _output_bytes([*command, "--path=" + os.fsdecode(name), oid.decode()], repo, env, b"")
        else:
            requests.extend(oid + b" " + name + b"\0")
            regular_files += 1

    # A filtered batch header reports the unconverted blob size. Count the
    # actual byte stream, deducting exactly H NUL and a trailing NUL per file.
    if requests:
        output = _output_bytes([*command, "--buffer", "--batch=H", "-Z"], repo, env, requests)
        size_total += output - 3 * regular_files
    return size_total


class RevisionCheckout:
    """The caller owns the empty scratch directory and its lifetime."""

    def __init__(self, repo: Path, commit: str, scratch: Path, command_runner: Callable = subprocess.run) -> None:
        scratch = scratch.absolute()
        self._runner = command_runner
        location = command_runner(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=repo, capture_output=True, check=True, timeout=120,
        )
        self._tree = scratch / "empty"
        self._tree.mkdir()
        self._env = {
            **os.environ, "GIT_DIR": os.fsdecode(location.stdout.removesuffix(b"\n")),
            "GIT_INDEX_FILE": str(scratch / "index"), "GIT_ATTR_SOURCE": commit,
        }
        self._options = [
            "git", "-c", f"core.hooksPath={scratch / 'hooks'}",
            "-c", "core.splitIndex=false", "-c", "core.fsmonitor=false",
        ]
        # A snapshot may apply Git's built-in conversions but cannot run a smudge program.
        self._options.extend(_no_smudge(self.git))
        self.git("read-tree", "--no-sparse-checkout", commit)

    def git(self, *args: str, paths: Iterable[bytes] = (), tree: Path | None = None) -> bytes:
        cwd = tree or self._tree
        return self._runner(
            [*self._options, f"--work-tree={cwd.absolute()}", *args], cwd=cwd, env=self._env,
            input=b"".join(name + b"\0" for name in paths), capture_output=True, check=True, timeout=120,
        ).stdout

    def modes(self, *paths: str) -> dict[bytes, bytes]:
        modes = {}
        for entry in self.git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", *paths).split(b"\0")[:-1]:
            meta, name = entry.split(b"\t", 1)
            modes[name] = meta.split()[0]
        return modes

    def write(self, destination: Path, paths: Iterable[bytes]) -> None:
        self.git("checkout-index", f"--prefix={destination.absolute().as_posix()}/", "-z", "--stdin", paths=paths)
