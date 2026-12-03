"""Export failed growth edits and unresolved index stages for independent recovery."""

import filecmp
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from blackhole_agent import entry_checkout
from blackhole_agent.file_guard import replace_file
from blackhole_agent.genesis_rollback import (
    PRIVATE_RECOVERY_NAMES, PRIVATE_RECOVERY_SUFFIXES, file_stamp, pack_index_blobs,
)
from blackhole_agent.kernels.run_receipt import FailureRecovery


def _git(repo: Path, *args: str, stdout=subprocess.PIPE, **options) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.longpaths=true", "-c", f"core.hooksPath={os.devnull}", *args], cwd=repo,
        stdout=stdout, stderr=subprocess.PIPE, check=True, timeout=90, **options,
    )
    return result.stdout or b""


def _conflict_archive(repo: Path, scratch: Path, base: str, unmerged: bytes, patches: tuple[Path, ...]) -> Path:
    path = scratch / "conflicts.pyz"
    names = {row.split(b"\t", 1)[1] for row in unmerged.split(b"\0")[:-1]}
    # update-index requires removing a path's stage zero before installing its unmerged entries.
    remove = b"0 " + b"0" * len(base) + b"\t"
    with ZipFile(path, "w", compression=ZIP_DEFLATED, strict_timestamps=False) as archive:
        archive.write(entry_checkout.__file__, "__main__.py")
        archive.writestr("HEAD", base)
        archive.writestr("index-info", b"".join(remove + name + b"\0" for name in sorted(names)) + unmerged)
        pack_index_blobs(repo, scratch, archive, unmerged)
        for patch in patches:
            if patch.stat().st_size:
                archive.write(patch, patch.name)
    path.chmod(0o600)
    return path


def _export(repo: Path, scope: list[str], base: str, receipt: Path) -> dict[str, str]:
    index = repo / os.fsdecode(_git(repo, "rev-parse", "--git-path", "index").rstrip(b"\r\n"))
    with tempfile.TemporaryDirectory(dir=receipt.parent) as directory:
        scratch = Path(directory).resolve()
        if scratch.is_relative_to(repo):
            scope = [*scope, ":(exclude,literal)" + scratch.relative_to(repo).as_posix()]
        private_index = scratch / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(private_index)}
        original_index = file_stamp(index)
        if original_index is not None:
            shutil.copy2(index, private_index)

        def diff(draft: Path, *options: str) -> None:
            with draft.open("wb") as stream:
                _git(repo, "diff", "--binary", "--full-index", "--unified=3", "--no-ext-diff", "--no-textconv", "--no-color",
                     "--no-renames", "--no-relative", "--ignore-submodules=dirty", "--submodule=short",
                     "--src-prefix=a/", "--dst-prefix=b/", *options, base, "--", *scope, env=env, stdout=stream)

        staged, working = scratch / "staged.patch", scratch / "working.patch"
        diff(staged, "--cached", "--ita-invisible-in-index", "--diff-filter=u")
        unmerged = _git(repo, "ls-files", "--full-name", "--unmerged", "-z", "--", *scope, env=env)
        others = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *scope, env=env)
        # Intent-to-add exposes loose files to diff without adding the contents of embedded repositories.
        additions = b"".join(name + b"\0" for name in others.split(b"\0") if name and not name.endswith(b"/"))
        if additions:
            _git(repo, "--literal-pathspecs", "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
                 input=additions, env=env)
        diff(working)
        outputs = [(working, ".patch", ("patch",)), (staged, ".staged.patch", ("staged_patch",))]
        if filecmp.cmp(working, staged, shallow=False):
            outputs = [(working, ".patch", ("patch", "staged_patch"))]
        errors = []
        if unmerged:
            try:
                bundle = _conflict_archive(repo, scratch, base, unmerged, (working, staged))
                outputs.append((bundle, ".conflicts.pyz", ("conflict_archive",)))
            except (OSError, subprocess.SubprocessError) as error:
                errors.append(f"Could not save unresolved stages: {error}")
        if _git(repo, "rev-parse", "HEAD").decode().strip() != base:
            return {"status": "skipped", "reason": "checkout HEAD changed", "base_head": base}
        if file_stamp(index) != original_index:
            return {"status": "skipped", "reason": "checkout index changed during recovery", "base_head": base}
        saved = {}
        for draft, suffix, fields in outputs:
            if not draft.stat().st_size:
                continue
            patch = receipt.with_suffix(suffix)
            try:
                replace_file(draft, patch)
                saved.update(dict.fromkeys(fields, patch.name))
            except OSError as error:
                errors.append(str(error))
        if errors:
            return {"base_head": base, **saved, "status": "partial" if saved else "error", "reason": "; ".join(errors)}
        return {"base_head": base, **saved, "status": "saved" if saved else "clean"}


def prepare_edit_recovery(repo: Path, output: Path, provider: str) -> FailureRecovery:
    """Pin a clean starting point before a mutation. Receipt failures keep their original exit."""
    repo, output = repo.resolve(), output.resolve()
    private = [*sorted(PRIVATE_RECOVERY_NAMES), *("*" + suffix for suffix in PRIVATE_RECOVERY_SUFFIXES)]
    scope = [".", *(f":(exclude,glob,icase)**/{name}" for name in private)]
    if output == repo:
        # A caller can put receipts at the checkout root alongside source files.
        for role, ext in (("task", "md"), ("last-message", "md"), ("run", "json"),
                          ("run", "patch"), ("run", "pyz"), ("provider-preflight", "json")):
            scope.append(f":(exclude,glob){provider}-{role}-[0-9]*T[0-9]*Z*.{ext}")
        scope.extend((f":(exclude,literal)latest-{provider}-run.json",
                      f":(exclude,literal)latest-{provider}-provider-preflight.json"))
    elif output.is_relative_to(repo):
        scope.append(":(exclude,literal)" + output.relative_to(repo).as_posix())
    skipped = ""
    try:
        base = _git(repo, "rev-parse", "--verify", "HEAD").decode().strip()
        if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--", *scope):
            skipped = "checkout had pending edits at dispatch"
    except (OSError, subprocess.SubprocessError) as exc:
        skipped = f"could not inspect the starting checkout: {exc}"

    def capture(receipt: Path) -> dict[str, str]:
        if skipped:
            return {"status": "skipped", "reason": skipped}
        try:
            return _export(repo, scope, base, receipt)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "error", "base_head": base, "reason": str(exc)}

    return capture
