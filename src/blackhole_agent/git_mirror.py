"""Read bounded pages from local Git history without changing the source repository."""

import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple

from blackhole_agent.revision_checkout import local_object_env


class InvalidGitMirror(ValueError):
    """The selected local history could not be read completely."""


class MirrorCommit(NamedTuple):
    oid: str
    timestamp: str
    subject: str


class GitMirror:
    def __init__(self, path: Path, destinations: tuple[Path, ...]) -> None:
        marker = path / ".git"
        self.directory = (marker if marker.exists() else path).resolve()
        self.env = local_object_env()
        # Resolve linked worktrees' gitfiles before starting the publication journal.
        self.directory = Path(os.fsdecode(self._git("rev-parse", "--absolute-git-dir")).rstrip("\r\n")).resolve()
        common = Path(os.fsdecode(self._git("rev-parse", "--path-format=absolute", "--git-common-dir")).rstrip("\r\n"))
        if any(destination.resolve().is_relative_to(root) for destination in destinations
               for root in (marker.resolve(), self.directory, common.resolve())):
            raise InvalidGitMirror("Keep intake outputs outside the mirror's Git metadata")

    def _git(self, *args: str, revisions: bytes | None = None) -> bytes:
        try:
            return subprocess.check_output(["git", f"--git-dir={self.directory}", *args],
                                           input=revisions, env=self.env, stderr=subprocess.PIPE, timeout=30)
        except subprocess.CalledProcessError as error:
            raise InvalidGitMirror(error.stderr.decode("utf-8", "replace").strip() or str(error)) from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise InvalidGitMirror(str(error)) from error

    def read_page(
        self, repo: str, requested_ref: str | None, cursors: dict[str, dict], limit: int,
    ) -> tuple[dict, list[MirrorCommit]] | None:
        """Finish one immutable range before observing the ref again. Publish the cursor with its page."""
        ref = requested_ref if requested_ref is not None else self._git("symbolic-ref", "HEAD").decode("utf-8").rstrip("\r\n")
        if not ref.startswith("refs/") or limit < 1:
            raise InvalidGitMirror("Use a fully qualified Git ref and a positive page size")
        self._git("check-ref-format", ref)
        if self._git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise InvalidGitMirror("A complete local commit history is required to track merges and rewrites")
        key = f"{repo.casefold()}:{ref}"
        cursor = cursors.get(key, {})
        if not isinstance(cursor, dict):
            raise InvalidGitMirror(f"Invalid cursor for {ref}")
        before, head, pending = cursor.get("tip"), cursor.get("target"), cursor.get("remaining", [])
        if not isinstance(pending, list) or ("target" in cursor) != bool(pending) or (pending and "tip" not in cursor):
            raise InvalidGitMirror(f"Invalid unfinished range for {ref}")
        saved = [cursor[name] for name in ("tip", "target") if name in cursor]
        for oid in saved + pending:
            if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid):
                raise InvalidGitMirror(f"Invalid saved commit for {ref}")
        if head is None:
            # Match the exact ref, then peel annotated tags to their commit.
            target = self._git("show-ref", "--hash", "--verify", ref).decode("ascii").strip()
            head = self._git("rev-parse", "--verify", f"{target}^{{commit}}").decode("ascii").strip()
        if before == head:
            return None
        remaining = dict.fromkeys(pending or [head])
        revisions = list(remaining)
        change = "initial"
        if before is not None:
            old_only = self._git("rev-list", "--max-count=1", before, f"^{head}", "--")
            change = "rewrite" if old_only else "fast_forward"
            revisions.append(f"^{before}")
        count = limit + 1 if before else 1  # The first observation publishes the tip only.
        data = self._git(
            "log", "--topo-order", "--no-patch", "--no-decorate", "--no-notes", "--no-show-signature", "--no-color",
            "--encoding=UTF-8", "-z", "--format=tformat:%H%x09%P%x09%cI%x09%s", f"--max-count={count}", "--stdin", "--",
            revisions="\n".join(revisions).encode("ascii") + b"\n",
        )
        rows = data.split(b"\0")[:-1]
        commits = []
        for row in rows[:limit]:
            oid, parents, stamp, subject = row.decode("utf-8", "replace").split("\t", 3)
            commits.append(MirrorCommit(oid, stamp, subject))
            # Topological order visits each child before its parents. Resume directly at the remaining parents.
            remaining.pop(oid, None)
            remaining.update(dict.fromkeys(parents.split()))
        complete = len(rows) <= limit
        remaining.pop(before, None)
        cursors[key] = {"tip": head} if complete else {"tip": before, "target": head, "remaining": list(remaining)}
        return {"kind": "git_mirror", "ref": ref, "change": change,
                "before": before, "head": head, "complete": complete}, commits
