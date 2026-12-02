"""Move the controller checkout forward to a commit already published.

The continuous loop pushes milestone commits to ``origin/main`` and leaves
the controller working tree on the older local ``main``. The editable
install loads that working tree, so the next mission create still executes
the pre-publication modules. A clean checkout that is a strict ancestor of
the published commit is fast-forwarded with ``git merge --ff-only``. A dirty
tree, a detached checkout, and a commit that is not a descendant stay where
they are. This module never resets, force-pushes, or deletes a worktree.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

_IMPORT_SCRIPT = """
import importlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "src"))
module = importlib.import_module(sys.argv[2])
value = getattr(module, sys.argv[3])
sys.stdout.write(str(value))
"""


def _run(
    command: Sequence[str],
    cwd: Path,
    command_runner: Callable[..., Any],
) -> subprocess.CompletedProcess[str]:
    timeout = {} if command_runner is subprocess.run else {"timeout": 120}
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_MERGE_AUTOEDIT="no")
    completed = command_runner(list(command), cwd=cwd, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", check=False, **timeout)
    if not isinstance(getattr(completed, "stdout", None), str):
        completed.stdout = "" if completed.stdout is None else str(completed.stdout)
    if not isinstance(getattr(completed, "stderr", None), str):
        completed.stderr = "" if completed.stderr is None else str(completed.stderr)
    return completed


def _text(completed: subprocess.CompletedProcess[str]) -> str:
    return (completed.stdout or "").strip()


def _blank(
    *,
    branch: str,
    reason: str,
    head: str = "",
    published: str = "",
    commands: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "adopted": False,
        "moved": False,
        "reason": reason,
        "branch": branch,
        "head_before": head,
        "head_after": head,
        "published": published,
        "reset_used": False,
        "commands": list(commands or []),
    }


def adopt_published_controller(
    repo_path: Path,
    published_sha: str,
    *,
    branch: str = "main",
    command_runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Fast-forward ``branch`` to ``published_sha`` when that is a clean descendant.

    ``adopted`` is true when HEAD equals the published commit after the call,
    including when the checkout was already there. ``moved`` is true only when
    this call advanced HEAD. ``reset_used`` is always false.
    """

    repo = Path(repo_path)
    wanted = str(published_sha or "").strip()
    commands: list[str] = []

    def git(*arguments: str) -> subprocess.CompletedProcess[str]:
        command = ["git", *arguments]
        commands.append(" ".join(command))
        return _run(command, repo, command_runner)

    if not wanted or wanted.startswith("-"):
        return _blank(branch=branch, reason="unresolvable", commands=commands)
    if not repo.exists() or not (repo / ".git").exists():
        return _blank(branch=branch, reason="not_a_repository", commands=commands)

    resolved = git("rev-parse", "--verify", "--end-of-options", f"{wanted}^{{commit}}")
    if resolved.returncode != 0:
        return _blank(branch=branch, reason="unresolvable", commands=commands)
    published = _text(resolved)

    head_cmd = git("rev-parse", "--verify", "HEAD")
    if head_cmd.returncode != 0:
        return _blank(branch=branch, reason="no_head", published=published, commands=commands)
    head_before = _text(head_cmd)
    unchanged = partial(_blank, branch=branch, head=head_before, published=published, commands=commands)

    checked_out = git("rev-parse", "--abbrev-ref", "HEAD")
    current_branch = _text(checked_out)
    if checked_out.returncode != 0 or current_branch in {"", "HEAD"}:
        return unchanged(reason="detached")
    if current_branch != branch:
        return unchanged(reason="not_controller_branch")

    if head_before == published:
        return {**unchanged(reason="already_current"), "adopted": True}

    status = git("status", "--porcelain=v1", "--untracked-files=normal")
    if status.returncode != 0:
        return unchanged(reason="status_failed")
    if (status.stdout or "").strip():
        return unchanged(reason="dirty")

    ancestor = git("merge-base", "--is-ancestor", head_before, published)
    if ancestor.returncode != 0:
        return unchanged(reason="not_fast_forward")

    merged = git("merge", "--ff-only", "--no-edit", published)
    head_after_cmd = git("rev-parse", "--verify", "HEAD")
    head_after = _text(head_after_cmd) or head_before
    moved = merged.returncode == 0 and head_after == published and head_after != head_before
    result = unchanged(reason="fast_forward" if moved else "merge_failed")
    result.update(head_after=head_after, adopted=moved, moved=moved)
    return result


def adopt_remote_controller(
    repo_path: Path,
    *,
    remote: str = "origin",
    branch: str = "main",
    command_runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Fast-forward the controller checkout to ``remote/branch`` when it exists."""

    repo = Path(repo_path)
    ref = f"refs/remotes/{remote}/{branch}"
    if not repo.exists() or not (repo / ".git").exists():
        return _blank(branch=branch, reason="not_a_repository")
    lookup = _run(
        ["git", "rev-parse", "--verify", "--end-of-options", ref],
        repo,
        command_runner,
    )
    if lookup.returncode != 0 or not _text(lookup):
        return _blank(branch=branch, reason="no_remote")
    return adopt_published_controller(
        repo,
        _text(lookup),
        branch=branch,
        command_runner=command_runner,
    )


def import_checkout_attribute(
    repo_path: Path,
    module: str,
    attribute: str,
    *,
    executable: str | None = None,
) -> dict[str, Any]:
    """Import ``module.attribute`` from ``repo/src`` in a fresh interpreter.

    The fresh process does not reuse this process's ``sys.modules``, so it
    reads the checkout that adoption just fast-forwarded.
    """

    repo = Path(repo_path)
    completed = subprocess.run(
        [
            executable or sys.executable,
            "-I",
            "-c",
            _IMPORT_SCRIPT,
            str(repo),
            module,
            attribute,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    value = completed.stdout if isinstance(completed.stdout, str) else ""
    return {
        "ok": completed.returncode == 0 and value != "",
        "exit_code": int(completed.returncode),
        "value": value.strip(),
        "stderr": (completed.stderr or "")[-400:],
    }


def storage_gate_needs_reimport(
    adoption: Mapping[str, Any],
    *,
    loaded_sha: str,
    checkout_sha: str,
) -> bool:
    """True when the in-memory storage gate is not the published checkout.

    The loop fast-forwards ``main`` during publication, before the next
    ``create_mission``. A reload that waits for this call to move HEAD keeps
    the module imported at process start, and the published gate never runs.
    An empty loaded sha has not been bound to a checkout either.
    """

    if adoption.get("moved"):
        return True
    checkout = str(checkout_sha or "").strip()
    if not checkout:
        return False
    return str(loaded_sha or "").strip() != checkout


def reimport_published_storage_budget(
    repo_path: Path,
    *,
    command_runner: Callable[..., Any] = subprocess.run,
) -> Any:
    """Return the storage-budget module that matches the controller checkout.

    Reloads when publication already moved HEAD, or when this process imported
    the gate at a different sha. Records the bound sha on the returned module.
    """

    import importlib

    import blackhole_agent.storage_budget as storage_budget

    try:
        adoption = adopt_remote_controller(repo_path, command_runner=command_runner)
    except Exception:
        adoption = {"moved": False, "reason": "adoption_failed"}
    head_cmd = _run(
        ["git", "rev-parse", "--verify", "HEAD"],
        Path(repo_path),
        command_runner,
    )
    checkout_sha = _text(head_cmd) if head_cmd.returncode == 0 else ""
    loaded_sha = str(getattr(storage_budget, "LOADED_CONTROLLER_SHA", "") or "")
    if storage_gate_needs_reimport(
        adoption,
        loaded_sha=loaded_sha,
        checkout_sha=checkout_sha,
    ):
        storage_budget = importlib.reload(storage_budget)
    if checkout_sha:
        storage_budget.LOADED_CONTROLLER_SHA = checkout_sha
    return storage_budget


_PUBLISHED_CREATOR_SCRIPT = """
import json
import sys
from inspect import signature
from pathlib import Path

root, result_path = map(Path, sys.argv[1:])
sys.path.insert(0, str(root / "src"))
from blackhole_agent.unbound import create_mission

payload = json.load(sys.stdin)
for key in ("repo_path", "output_dir", "worktree_parent"):
    if payload.get(key):
        payload[key] = Path(payload[key])
if not payload.get("creation_id") or "creation_id" not in signature(create_mission).parameters:
    payload.pop("creation_id", None)
try:
    result = {"state": str(create_mission(**payload))}
except Exception as error:
    storage = sys.modules.get("blackhole_agent.storage_budget")
    if not isinstance(error, getattr(storage, "StorageBudgetRefusal", ())):
        raise
    result = {"refusal": error.reason, "receipt": error.receipt}
result_path.write_text(json.dumps(result), encoding="utf-8")
"""


def _spawn_published_creator(repo_path: Path, call: Mapping[str, Any]) -> Path:
    """Return the published creator's state path or propagate its storage refusal across the process boundary."""

    repo_path = repo_path.resolve()
    options = ("goal", "done_when", "kernel", "target_branch", "branch_prefix",
               "output_dir", "worktree_parent", "creation_id")
    payload = {key: call[key] for key in options if call.get(key)}
    payload.update(repo_path=call.get("repo_path") or repo_path, model=call.get("model"), profile=call.get("profile"),
                   timeout_seconds=int(call.get("timeout_seconds") or 7200))
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    env["GIT_TERMINAL_PROMPT"] = "0"
    with tempfile.TemporaryDirectory(prefix="bh-creator-") as tmp:
        directory = Path(tmp)
        result_path = directory / "result.json"
        # A fast-forward can replace a module with same-size source in the same timestamp tick.
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-X", f"pycache_prefix={directory / 'cache'}", "-c",
             _PUBLISHED_CREATOR_SCRIPT, str(repo_path), str(result_path)],
            cwd=repo_path,
            input=json.dumps(payload, default=os.fspath),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=env,
        )
        if completed.returncode != 0 or not result_path.is_file():
            detail = (completed.stderr or completed.stdout or "").strip() or f"exit {completed.returncode}"
            raise RuntimeError(detail[-2000:])
        result = json.loads(result_path.read_bytes())
    if "refusal" in result:
        from blackhole_agent.storage_budget import StorageBudgetRefusal

        raise StorageBudgetRefusal(result["refusal"], result["receipt"])
    text = result["state"].strip()
    if not text:
        raise RuntimeError("published create_mission returned an empty path")
    return Path(text)


def invoke_published_mission_creator(
    repo_path: Path,
    captured: Callable[..., Any],
    call: Mapping[str, Any],
    *,
    reload_default: bool = False,
) -> Any:
    """Load the current controller and its imports for each default creation."""
    runner = call.get("command_runner", subprocess.run)
    resolver = call.get("kernel_resolver")
    custom_resolver = resolver is not None and getattr(resolver, "__name__", "") != "resolve_unbound_kernel"
    if (
        not reload_default
        or runner is not subprocess.run
        or custom_resolver
        or not (repo_path / "src" / "blackhole_agent" / "unbound.py").is_file()
    ):
        return captured(**dict(call))
    return _spawn_published_creator(repo_path, call)


def commands_use_reset(report: Mapping[str, Any]) -> bool:
    """True when a reported git command resets history."""

    if report.get("reset_used") is True:
        return True
    for command in report.get("commands") or []:
        parts = str(command).split()
        if "reset" in parts or "--hard" in parts:
            return True
    return False
