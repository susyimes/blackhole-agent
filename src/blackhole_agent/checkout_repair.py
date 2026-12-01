"""Reconstruct missing blobs of one Git commit from surviving working files."""

import os
import subprocess
import tempfile
from functools import partial
from pathlib import Path
from typing import BinaryIO

from blackhole_agent.revision_checkout import disabled_git_filters, parse_worktrees
from blackhole_agent.storage_budget import unavailable_checkout_blobs


def _git(repo: Path, *args: str, env: dict[str, str], input: bytes | None = None,
         stdin: BinaryIO | None = None, stdout: BinaryIO | int = subprocess.PIPE) -> bytes:
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=repo, env=env, check=True,
                            timeout=120, stderr=subprocess.PIPE, stdin=stdin, input=input, stdout=stdout)
    return result.stdout or b""


def _object_dir(repo: Path, env: dict[str, str]) -> Path:
    path = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", env=env)
    return Path(os.fsdecode(path.removesuffix(b"\n")))


def _recover_worktree(worktree: Path, objects: Path, wanted: set[str], recovered: dict[str, dict[str, str]],
                      env: dict[str, str], quarantine: dict[str, str]) -> None:
    if worktree.resolve() != worktree or not (worktree / ".git").exists() or _object_dir(worktree, env) != objects:
        return
    git = partial(_git, worktree, env=env)
    conversions = [["hash-object", "--no-filters"]]
    try:
        conversions.append([*disabled_git_filters(git, "clean"), "hash-object"])
    except ValueError:
        pass  # An unrepresentable driver override still permits literal recovery.
    for entry in git("ls-files", "--stage", "-z").split(b"\0")[:-1]:
        metadata, raw_name = entry.split(b"\t", 1)
        mode, oid, stage = metadata.decode("ascii").split()
        if stage != "0" or mode not in {"100644", "100755"} or oid not in wanted or oid in recovered:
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
    """Install only matching Git objects. Report any paths still missing after repair."""
    selectors = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_ATTR_SOURCE"}
    env = {key: value for key, value in os.environ.items() if key not in selectors}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")
    git = partial(_git, repo, env=env)
    commit = git("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode("ascii").strip()
    missing = unavailable_checkout_blobs(repo, commit, env=env)
    recovered = {}
    if missing:
        wanted = set(missing.values())
        objects = _object_dir(repo, env)
        worktrees = parse_worktrees(os.fsdecode(git("worktree", "list", "--porcelain", "-z")))
        with tempfile.TemporaryDirectory(prefix="blackhole-blob-repair-") as directory:
            # Git's C-quoted search path accepts octal bytes, including literal path-list separators.
            alternate = '"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(objects)) + '"'
            quarantine = {**env, "GIT_OBJECT_DIRECTORY": directory,
                          "GIT_ALTERNATE_OBJECT_DIRECTORIES": alternate}
            for record in worktrees:
                if "bare" in record or "prunable" in record:
                    continue
                try:
                    _recover_worktree(Path(record["worktree"]), objects, wanted, recovered, env, quarantine)
                except (OSError, subprocess.SubprocessError):
                    continue  # A removed or unreadable worktree does not preclude another donor.
                if wanted == recovered.keys():
                    break
            if recovered:
                with tempfile.TemporaryFile() as pack:
                    git("pack-objects", "--stdout", env=quarantine, stdout=pack,
                        input="".join(f"{oid}\n" for oid in recovered).encode("ascii"))
                    pack.seek(0)
                    git("unpack-objects", "-q", stdin=pack)
        missing = unavailable_checkout_blobs(repo, commit, env=env)
        for oid in missing.values():
            recovered.pop(oid, None)
    return {"ok": not missing, "commit": commit, "recovered": recovered, "unavailable_blobs": missing}
