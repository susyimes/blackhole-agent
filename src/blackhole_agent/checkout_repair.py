"""Recover pinned Git objects from registered worktrees or an independent local repository."""

import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import BinaryIO

from blackhole_agent.revision_checkout import disabled_git_filters, local_object_env, parse_worktrees
from blackhole_agent.storage_budget import checkout_gaps, checkout_tree_inventory

IndexEntries = tuple[Path, list[bytes]]


def _git(repo: Path, *args: str, env: dict[str, str], input: bytes | None = None,
         stdin: BinaryIO | None = None, stdout: BinaryIO | int = subprocess.PIPE) -> bytes:
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *args],
                            cwd=repo, env=env, check=True,
                            timeout=120, stderr=subprocess.PIPE, stdin=stdin, input=input, stdout=stdout)
    return result.stdout or b""


def _object_dir(repo: Path, env: dict[str, str]) -> Path:
    path = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", env=env)
    return Path(os.fsdecode(path.removesuffix(b"\n")))


def _indexes(repo: Path, objects: Path, env: dict[str, str]) -> Iterator[IndexEntries]:
    for record in parse_worktrees(os.fsdecode(_git(repo, "worktree", "list", "--porcelain", "-z", env=env))):
        if "bare" in record or "prunable" in record:
            continue
        worktree = Path(record["worktree"])
        try:
            if worktree.resolve() != worktree or not (worktree / ".git").exists() or _object_dir(worktree, env) != objects:
                continue
            listing = _git(worktree, "ls-files", "--stage", "-z", env=env)
            yield worktree, [row for row in listing.split(b"\0") if row.partition(b"\t")[0].endswith(b" 0")]
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue  # A removed or unreadable donor does not preclude another one.


def _alternates(*paths: Path) -> str:
    # Git's C-quoted paths can represent non-ASCII bytes and literal path-list separators.
    return os.pathsep.join('"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(path)) + '"' for path in paths)


def _missing_objects(repo: Path, env: dict[str, str], *, input: bytes | None = None,
                     stdin: BinaryIO | None = None) -> list[str]:
    with tempfile.TemporaryFile() as checked:
        _git(repo, "cat-file", "--batch-check=%(objectname)", input=input, stdin=stdin, stdout=checked, env=env)
        checked.seek(0)
        return sorted(row.split()[0].decode("ascii") for row in checked if row.endswith(b" missing\n"))


def _missing_history(repo: Path, objects: Path, inventory: BinaryIO, env: dict[str, str]) -> list[str]:
    inventory.seek(0)
    if not (objects / "info/alternates").is_file():
        return _missing_objects(repo, env, stdin=inventory)
    # A shared clone can read borrowed objects today and lose them when the backup disconnects.
    needed = {row.rstrip() for row in inventory}
    for fan in objects.iterdir():
        if re.fullmatch("[0-9a-f]{2}", fan.name) and fan.is_dir():
            needed.difference_update(os.fsencode(fan.name + entry.name) for entry in fan.iterdir() if entry.is_file())
    for index in (objects / "pack").glob("*.idx"):
        if index.with_suffix(".pack").is_file():
            with index.open("rb") as stream, tempfile.TemporaryFile() as listing:
                _git(repo, "show-index", stdin=stream, stdout=listing, env=env)
                listing.seek(0)
                needed.difference_update(row.split()[1] for row in listing)
    return sorted(oid.decode("ascii") for oid in needed)


def _install(repo: Path, oids: list[str], source: dict[str, str], env: dict[str, str], *, strict: bool = False) -> None:
    if not oids:
        return
    with tempfile.TemporaryDirectory(prefix="blackhole-repair-pack-") as directory:
        path = Path(directory) / "objects.pack"
        with path.open("w+b") as pack:
            _git(repo, "pack-objects", "--stdout", input="".join(f"{oid}\n" for oid in oids).encode("ascii"),
                 stdout=pack, env=source)
            # Compute the IDs from the pack bytes before publishing anything to the recipient.
            checks = ["--strict"] if strict else []  # A worktree repair may legitimately restore only part of a tree.
            _git(repo, "index-pack", *checks, str(path), env=env)
            with path.with_suffix(".idx").open("rb") as index:
                listing = _git(repo, "show-index", stdin=index, env=env)
            if {row.split()[1].decode("ascii") for row in listing.splitlines()} != set(oids):
                raise ValueError("Recovered pack does not contain exactly the requested object IDs")
            pack.seek(0)
            _git(repo, "index-pack", "--stdin", *checks, stdin=pack, env=env)


def repair_history(repo: Path, pin: str, donor: Path) -> dict:
    """Install only the missing objects reachable from an exact commit, including all parents."""
    env = local_object_env()
    object_format = _git(repo, "rev-parse", "--show-object-format", env=env).decode().strip()
    if _git(donor, "rev-parse", "--show-object-format", env=env).decode().strip() != object_format:
        raise ValueError("Backup and destination use different Git object formats")
    width = {"sha1": 40, "sha256": 64}[object_format]
    if len(pin) != width or not re.fullmatch("[0-9a-fA-F]+", pin):
        raise ValueError(f"Supply the full {width}-digit Git commit ID")
    pin = pin.lower()
    objects, backup = _object_dir(repo, env), _object_dir(donor, env)
    with tempfile.TemporaryDirectory(prefix="blackhole-history-") as directory, tempfile.TemporaryFile() as inventory:
        # Walk objects without either repository's refs, shallow boundaries, grafts or commit-graph caches.
        view = Path(directory)
        walk = {**env, "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alternates(objects, backup)}
        for key in ("GIT_GRAFT_FILE", "GIT_SHALLOW_FILE"):
            walk.pop(key, None)
        _git(view, "init", "--quiet", "--bare", "--template=", f"--object-format={object_format}", env=env)
        if _git(view, "cat-file", "-t", pin, env=walk).strip() != b"commit":
            raise ValueError("The supplied object is not a commit")
        _git(view, "-c", "core.commitGraph=false", "rev-list", "--objects", "--no-object-names",
             "--missing=print", pin, "--", env=walk, stdout=inventory)
        inventory.seek(0)
        gaps = [row[1:].strip().decode("ascii") for row in inventory if row.startswith(b"?")]
        if gaps:
            return {"ok": False, "commit": pin, "unavailable_objects": gaps, "restored_objects": 0}
        missing = _missing_history(repo, objects, inventory, env)
    _install(repo, missing, dict(env, GIT_ALTERNATE_OBJECT_DIRECTORIES=_alternates(backup)), env, strict=True)
    return {"ok": True, "commit": pin, "restored_objects": len(missing)}


def _rebuild_trees(repo: Path, commit: str, indexes: Iterator[IndexEntries], scratch: Path, quarantine: dict[str, str],
                   env: dict[str, str]) -> list[str]:
    # Start from index entries, never its cache-tree extension, which may name the lost object.
    for worktree, entries in indexes:
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            private = {**quarantine, "GIT_INDEX_FILE": str(Path(directory) / "index")}
            git = partial(_git, worktree, "-c", "core.splitIndex=false", "-c", "core.sparseCheckout=false",
                          "-c", "core.ignoreCase=false", env=private)
            try:
                git("update-index", "-z", "--index-info", input=b"".join(row + b"\0" for row in entries))
                git("write-tree", "--missing-ok")
            except (OSError, subprocess.SubprocessError):
                continue
    # Quarantine can contain unrelated staged trees. Export only missing IDs reachable from the pinned commit.
    reachable, _ = checkout_tree_inventory(repo, commit, quarantine)
    return _missing_objects(repo, env, input="".join(f"{oid}\n" for oid in reachable).encode("ascii"))


def _recover_worktree(worktree: Path, entries: list[bytes], wanted: set[str], recovered: dict[str, dict[str, str]],
                      env: dict[str, str], quarantine: dict[str, str]) -> None:
    git = partial(_git, worktree, env=env)
    conversions = [["hash-object", "--no-filters"]]
    try:
        conversions.append([*disabled_git_filters(git, "clean"), "hash-object"])
    except ValueError:
        pass  # An unrepresentable driver override still permits literal recovery.
    for entry in entries:
        metadata, raw_name = entry.split(b"\t", 1)
        mode, oid, _ = metadata.decode("ascii").split()
        if mode not in {"100644", "100755"} or oid not in wanted or oid in recovered:
            continue
        name = os.fsdecode(raw_name)
        path = worktree / name
        try:
            if not path.is_file() or path.resolve(strict=True) != path:
                continue
        except (OSError, RuntimeError):
            continue
        for options in conversions:
            # A donor can change between reads. Write only to quarantine, then admit the verified ID to the pack.
            try:
                if git(*options, "--", name).strip() != oid.encode():
                    continue
                stored = git(*options, "-w", "--", name, env=quarantine).strip()
            except subprocess.CalledProcessError:
                continue
            if stored == oid.encode():
                recovered[oid] = {"worktree": str(worktree), "path": name}
                break


def repair_checkout_blobs(repo: Path, revision: str) -> dict:
    """Restore verified Git objects and identify any missing directory IDs or file paths."""
    env = local_object_env()
    git = partial(_git, repo, env=env)
    commit = git("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode("ascii").strip()
    trees, missing = checkout_gaps(repo, commit, env)
    recovered = {}
    restored = []
    if trees or missing:
        objects = _object_dir(repo, env)
        with tempfile.TemporaryDirectory(prefix="blackhole-blob-repair-") as directory:
            scratch = Path(directory)
            (scratch / "objects").mkdir()
            quarantine = {**env, "GIT_OBJECT_DIRECTORY": str(scratch / "objects"),
                          "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alternates(objects)}
            if trees:
                restored = _rebuild_trees(repo, commit, _indexes(repo, objects, env), scratch, quarantine, env)
                _, missing = checkout_gaps(repo, commit, quarantine)
            if missing:
                wanted = set(missing.values())
                for worktree, entries in _indexes(repo, objects, env):
                    try:
                        _recover_worktree(worktree, entries, wanted, recovered, env, quarantine)
                    except (OSError, subprocess.SubprocessError):
                        continue
                    if wanted == recovered.keys():
                        break
            _install(repo, [*restored, *recovered], quarantine, env)
            trees, missing = checkout_gaps(repo, commit, env)
        for oid in missing.values():
            recovered.pop(oid, None)
    return {"ok": not (trees or missing), "commit": commit, "recovered": recovered, "unavailable_blobs": missing,
            "recovered_trees": restored, "unavailable_trees": trees}
