"""Redirect durable writes during verification to preserve checkout bytes.

When BLACKHOLE_DURABLE_ROOT is set, each Git worktree has its own directory
inside the overlay. Reads fall through to the checkout until a write or
tombstone exists. Subprocesses inherit the setting and the mapping reads it
on every call. With the variable unset, durable state stays in the checkout.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Iterator

OVERLAY_ENV = "BLACKHOLE_DURABLE_ROOT"


@contextmanager
def durable_overlay_session(root: Path | None = None) -> Iterator[Path | None]:
    """Reuse the active overlay or expose a scoped one to child processes."""
    existing = overlay_root()
    if existing is not None:
        yield existing
        return
    context = nullcontext(root) if root is not None else tempfile.TemporaryDirectory(prefix="blackhole-durable-overlay-")
    with context as directory:
        previous = os.environ.get(OVERLAY_ENV)
        os.environ[OVERLAY_ENV] = str(directory)
        try:
            yield Path(directory)
        finally:
            if previous is None:
                os.environ.pop(OVERLAY_ENV, None)
            else:
                os.environ[OVERLAY_ENV] = previous


def overlay_root() -> Path | None:
    """Return the active overlay root, or ``None`` when the overlay is off."""

    raw = os.environ.get(OVERLAY_ENV, "").strip()
    if not raw:
        return None
    return Path(raw).resolve()


def worktree_overlay_key(base: Path) -> str:
    """Stable overlay key for one worktree root.

    A shared session overlay sees many worktrees at once; keying by the
    resolved root keeps identical relative layouts from different worktrees
    (every checkout has a ``capabilities/ledger.json``) from colliding.
    """

    resolved = base.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return f"{resolved.name}-{digest}"


def _worktree_root(path: Path) -> Path | None:
    """Return the enclosing Git worktree root for ``path``, if any.

    A linked worktree has a ``.git`` file instead of a directory, so existence
    is checked rather than directory-ness. ``path`` may not exist yet; the
    walk starts at its parent in that case.
    """

    start = path if path.is_dir() else path.parent
    for candidate in (start, *start.parents):
        # A stray .git at a drive/filesystem root must not claim unrelated temp
        # fixtures (or every durable write on the host) as repository state.
        if candidate.parent == candidate:
            break
        if (candidate / ".git").exists():
            return candidate
    return None


def _tombstone_path(overlay_path: Path) -> Path:
    return overlay_path.with_suffix(overlay_path.suffix + ".deleted")


def _overlay_path(target: Path) -> Path | None:
    root = overlay_root()
    if root is None:
        return None
    resolved = target.resolve()
    base = _worktree_root(resolved)
    return root / worktree_overlay_key(base) / resolved.relative_to(base) if base is not None else None


def durable_write_path(path: Path | str) -> Path:
    """Redirect a worktree write into the overlay and clear any deletion mask."""
    target = Path(path)
    overlay_path = _overlay_path(target)
    if overlay_path is None:
        return target
    tombstone = _tombstone_path(overlay_path)
    if tombstone.exists():
        tombstone.unlink()
    return overlay_path


def durable_read_path(path: Path | str) -> Path:
    """Read the overlay copy or masked path, falling through to the checkout."""
    target = Path(path)
    overlay_path = _overlay_path(target)
    if overlay_path is not None and (overlay_path.exists() or _tombstone_path(overlay_path).exists()):
        return overlay_path
    return target


def durable_forget(path: Path | str) -> None:
    """Mask a durable path in the overlay, or delete it directly outside one."""
    target = Path(path)
    overlay_path = _overlay_path(target)
    if overlay_path is None:
        target.unlink(missing_ok=True)
        return
    overlay_path.unlink(missing_ok=True)
    tombstone = _tombstone_path(overlay_path)
    tombstone.parent.mkdir(parents=True, exist_ok=True)
    tombstone.write_text("deleted\n", encoding="utf-8")
