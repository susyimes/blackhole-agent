"""Export the working changes of a failed growth attempt for review with git apply."""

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
    # Preserve staged additions (including forced adds) and the worker's live index.
    # Intent-to-add also makes eligible untracked files visible to a single binary-safe diff.
    others = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *scope).split(b"\0")
    # Git lists embedded repositories as directories. Their contents belong to a separate index.
    additions = b"".join(name + b"\0" for name in others if name and not name.endswith(b"/"))
    index = repo / os.fsdecode(_git(repo, "rev-parse", "--git-path", "index").rstrip(b"\r\n"))
    with tempfile.TemporaryDirectory(dir=receipt.parent) as directory:
        scratch = Path(directory).resolve()
        private_index = scratch / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(private_index)}
        if index.exists():
            shutil.copy2(index, private_index)
        if additions:
            _git(repo, "--literal-pathspecs", "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
                 input=additions, env=env)
        draft = scratch / "edits.patch"
        with draft.open("wb") as stream:
            _git(repo, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color",
                 "--no-renames", "--no-relative", "--ignore-submodules=dirty", "--submodule=short",
                 "--src-prefix=a/", "--dst-prefix=b/", base,
                 "--", *scope, env=env, stdout=stream)
        if _git(repo, "rev-parse", "HEAD").decode().strip() != base:
            return {"status": "skipped", "reason": "checkout HEAD changed", "base_head": base}
        if not draft.stat().st_size:
            return {"status": "clean", "base_head": base}
        patch = receipt.with_suffix(".patch")
        replace_file(draft, patch)
        return {"status": "saved", "base_head": base, "patch": patch.name}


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
