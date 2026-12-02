"""Export a failed growth run's staged and working changes for review with git apply."""

import filecmp
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.file_guard import replace_file
from blackhole_agent.kernels.run_receipt import FailureRecovery


def _git(repo: Path, *args: str, stdout=subprocess.PIPE, **options) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.longpaths=true", "-c", f"core.hooksPath={os.devnull}", *args], cwd=repo,
        stdout=stdout, stderr=subprocess.PIPE, check=True, timeout=90, **options,
    )
    return result.stdout or b""


def _export(repo: Path, scope: list[str], base: str, receipt: Path) -> dict[str, str]:
    index = repo / os.fsdecode(_git(repo, "rev-parse", "--git-path", "index").rstrip(b"\r\n"))
    with tempfile.TemporaryDirectory(dir=receipt.parent) as directory:
        scratch = Path(directory).resolve()
        if scratch.is_relative_to(repo):
            scope = [*scope, ":(exclude,literal)" + scratch.relative_to(repo).as_posix()]
        private_index = scratch / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(private_index)}
        if index.exists():
            shutil.copy2(index, private_index)

        def diff(draft: Path, *options: str) -> None:
            with draft.open("wb") as stream:
                _git(repo, "diff", "--binary", "--full-index", "--unified=3", "--no-ext-diff", "--no-textconv", "--no-color",
                     "--no-renames", "--no-relative", "--ignore-submodules=dirty", "--submodule=short",
                     "--src-prefix=a/", "--dst-prefix=b/", *options, base, "--", *scope, env=env, stdout=stream)

        staged, working = scratch / "staged.patch", scratch / "working.patch"
        diff(staged, "--cached", "--ita-invisible-in-index", "--diff-filter=u")
        unmerged = _git(repo, "ls-files", "--unmerged", "-z", "--", *scope, env=env)
        others = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *scope, env=env)
        # Intent-to-add exposes loose files to diff without adding the contents of embedded repositories.
        additions = b"".join(name + b"\0" for name in others.split(b"\0") if name and not name.endswith(b"/"))
        if additions:
            _git(repo, "--literal-pathspecs", "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
                 input=additions, env=env)
        diff(working)
        if _git(repo, "rev-parse", "HEAD").decode().strip() != base:
            return {"status": "skipped", "reason": "checkout HEAD changed", "base_head": base}
        outputs = [(working, ".patch", ("patch",)), (staged, ".staged.patch", ("staged_patch",))]
        if filecmp.cmp(working, staged, shallow=False):
            outputs = [(working, ".patch", ("patch", "staged_patch"))]
        saved = {}
        errors = ["Unresolved merge stages remain in the original index"] if unmerged else []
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
    from blackhole_agent.genesis_rollback import PRIVATE_RECOVERY_NAMES, PRIVATE_RECOVERY_SUFFIXES

    repo, output = repo.resolve(), output.resolve()
    private = [*sorted(PRIVATE_RECOVERY_NAMES), *("*" + suffix for suffix in PRIVATE_RECOVERY_SUFFIXES)]
    scope = [".", *(f":(exclude,glob,icase)**/{name}" for name in private)]
    if output == repo:
        # A caller can put receipts at the checkout root alongside source files.
        for role, ext in (("task", "md"), ("last-message", "md"), ("run", "json"),
                          ("run", "patch"), ("provider-preflight", "json")):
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
