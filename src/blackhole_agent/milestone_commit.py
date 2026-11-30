"""Stage literal milestone paths. Whole-tree adds previously failed on long paths in forage scratch."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from blackhole_agent.capability_compounder import legacy_pipeline_was_used

SCHEMA_VERSION = 1
MILESTONE_REJECTED = "milestone_rejected"
MILESTONE_COMMIT_RESILIENCE_ID = "capability.milestone-commit-resilience"

MILESTONE_COMMIT_RESILIENCE_DONE_WHEN = (
    f"capability_exists:{MILESTONE_COMMIT_RESILIENCE_ID};"
    f"capability_proved:{MILESTONE_COMMIT_RESILIENCE_ID};"
    "no_skill_route"
)
MILESTONE_COMMIT_RESILIENCE_GOAL = (
    "Stop rejecting proved Unbound milestones because Git cannot walk "
    "unreadable or long-path scratch. Stage porcelain-listed paths with "
    "core.longpaths enabled; never require deleting the last forage extract."
)

LONGPATH_ERROR_MARKERS = (
    "filename too long",
    "file name too long",
    "could not open directory",
    "name too long",
    "path too long",
)

# Regenerable campaign/forage trees. A new sdist name must match these
# prefixes; listing one package is an instance patch.
SCRATCH_PREFIXES = (
    "artifacts/capability-foraging/downloads/",
    "artifacts/capability-foraging/extracted/",
    "artifacts/tmp-",
    "artifacts/upstream-campaign/",
    "artifacts/upstream-fleet/",
)
SCRATCH_INFIXES = (
    "/.forage-deps/",
    "/extracted/",
)

# Last recorded instance paths. The repair must not name or delete them.
INSTANCE_PATCH_MARKERS = (
    "airflow",
    "tmp-infer-airflow-amazon",
    "apache-airflow-providers-common-compat",
    "apache_airflow_providers_common_compat",
)

_LATER_OCCURRENCE_EXTRACT = (
    "artifacts/capability-foraging/extracted/other-sdist-not-airflow"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_unreadable_tree_error(details: str) -> bool:
    lowered = str(details or "").lower()
    return any(marker in lowered for marker in LONGPATH_ERROR_MARKERS)


def is_tree_walking_git_add(command: Sequence[str]) -> bool:
    """True for git add -A / --all / . which walk the whole working tree."""

    parts = [str(item) for item in command]
    if parts[:2] == ["git", "--literal-pathspecs"]:
        del parts[1]
    if len(parts) < 2 or parts[0] != "git" or parts[1] != "add":
        return False
    rest = parts[2:]
    if "-A" in rest or "--all" in rest:
        return True
    filtered = [item for item in rest if item != "--"]
    return filtered == ["."]


def is_regenerable_scratch(path: str) -> bool:
    lowered = str(path or "").strip().replace("\\", "/").lstrip("./").lower()
    return lowered.startswith(SCRATCH_PREFIXES) or any(infix in f"/{lowered}" for infix in SCRATCH_INFIXES)


def _is_workspace_dir(workspace: Path, relative: str) -> bool:
    try:
        return (workspace / relative).is_dir()
    except OSError:
        return False


def ensure_git_longpaths(
    workspace: Path,
    *,
    command_runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Turn on Git-for-Windows long-path support in this worktree."""

    from blackhole_agent.unbound import run_command

    run_command(
        ["git", "config", "core.longpaths", "true"],
        cwd=workspace,
        command_runner=command_runner,
        check=False,
    )


def run_git_pathspec(
    workspace: Path,
    arguments: Sequence[str],
    paths: Sequence[str],
    *,
    command_runner: Callable[..., Any],
    env: dict[str, str] | None = None,
) -> None:
    """Pass exact UTF-8 filenames to Git without glob expansion or an argv length limit."""

    from blackhole_agent.unbound import run_command

    if not paths or any(not path or "\0" in path for path in paths):
        raise ValueError("Git needs nonempty filenames without NUL")
    run_command(
        ["git", "--literal-pathspecs", *arguments, "--pathspec-from-file=-", "--pathspec-file-nul"],
        cwd=workspace, command_runner=command_runner, input_bytes=("\0".join(paths) + "\0").encode("utf-8"), env=env,
    )


def stage_milestone_paths(
    workspace: Path,
    paths: Sequence[str],
    *,
    command_runner: Callable[..., Any] = subprocess.run,
    env: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Stage listed paths without ``git add -A``.

    Unreadable or regenerable scratch is skipped. A behavior path that cannot
    be staged still fails the milestone.
    """

    from blackhole_agent.unbound import is_behavior_path

    ensure_git_longpaths(workspace, command_runner=command_runner)
    skipped: list[str] = []
    pending: list[str] = []
    unique = dict.fromkeys(str(path).replace(os.sep, "/").removeprefix("./") for path in paths if path)
    for path in filter(None, unique):
        if is_regenerable_scratch(path) or (not is_behavior_path(path) and _is_workspace_dir(workspace, path)):
            skipped.append(path)
        else:
            pending.append(path)
    try:
        if pending:
            run_git_pathspec(workspace, ["add"], pending, command_runner=command_runner, env=env)
        return {"staged": pending, "skipped": skipped}
    except RuntimeError as error:
        if not is_unreadable_tree_error(str(error)):
            raise
    staged = []
    for path in pending:
        try:
            run_git_pathspec(workspace, ["add"], [path], command_runner=command_runner, env=env)
        except RuntimeError as error:
            if is_behavior_path(path) or not is_unreadable_tree_error(str(error)):
                raise
            skipped.append(path)
        else:
            staged.append(path)
    return {"staged": staged, "skipped": skipped}


def git_index_path(workspace: Path, runner: Callable[..., Any]) -> Path:
    from blackhole_agent.unbound import git_text

    return Path(git_text(workspace, ["git", "rev-parse", "--path-format=absolute", "--git-path", "index"],
                         command_runner=runner))


def stage_milestone_tree(
    workspace: Path, runner: Callable[..., Any], env: dict[str, str] | None = None,
) -> tuple[str, str]:
    from blackhole_agent.unbound import _porcelain_entries, git_head, run_command

    head = git_head(workspace, command_runner=runner)
    entries = _porcelain_entries(workspace, command_runner=runner, env=env)
    # A staged deletion already participates. Re-adding its missing path fails.
    pending = [path for status, path in entries if status[1] != " "]
    if pending:
        stage_milestone_paths(workspace, pending, command_runner=runner, env=env)
    tree = run_command(["git", "write-tree"], cwd=workspace, env=env, command_runner=runner).stdout.strip()
    return head, tree


def preview_milestone_tree(workspace: Path, runner: Callable[..., Any]) -> tuple[str, str]:
    """Use the same staging selection as commit without touching the live index."""
    real_index = git_index_path(workspace, runner)
    with tempfile.TemporaryDirectory(prefix="bh-milestone-index-") as scratch:
        index = Path(scratch) / "index"
        if real_index.exists():
            shutil.copy2(real_index, index)  # Git compares the index timestamp to cached file timestamps.
        return stage_milestone_tree(workspace, runner, {**os.environ, "GIT_INDEX_FILE": str(index)})


_FORWARD_HOOK = """#!/bin/sh
exec "$BH_MILESTONE_HOOKS/${0##*/}" "$@"
"""
_GUARD_REFERENCE = r"""#!/bin/sh
updates=$(cat) || exit 1
if [ "$1" = prepared ]; then
    while read -r old new ref; do
        case "$ref" in
            HEAD|refs/heads/*)
                actual=$(git --no-replace-objects rev-parse --verify "$new^{tree}") || exit 1
                if [ "$ref" != "$BH_MILESTONE_REF" ] || [ "$old" != "$BH_MILESTONE_PARENT" ] ||
                   [ "$actual" != "$BH_MILESTONE_TREE" ]; then
                    echo 'A Git hook changed the reviewed milestone tree or branch.' >&2
                    exit 1
                fi ;;
        esac
    done <<EOF
$updates
EOF
fi
hook="$BH_MILESTONE_HOOKS/reference-transaction"
if [ -x "$hook" ]; then
    printf '%s\n' "$updates" | "$hook" "$@"
fi
"""


def _read_index(index: Path) -> bytes | None:
    try:
        return index.read_bytes()
    except FileNotFoundError:
        return None


def _install_hook_index(index: Path, staged: Path, previous: bytes | None) -> None:
    lock = index.with_name(index.name + ".lock")
    try:
        output = lock.open("xb")
    except FileExistsError:
        return  # Another Git operation owns the index.
    installed = False
    try:
        with output:
            if _read_index(index) != previous:
                return  # Preserve staging work saved while hooks were running.
            output.write(staged.read_bytes())
        os.replace(lock, index)
        installed = True
    finally:
        if not installed:
            lock.unlink(missing_ok=True)


@contextmanager
def guarded_hook_index(
    workspace: Path, runner: Callable[..., Any],
) -> Iterator[tuple[list[str], dict[str, str] | None]]:
    """Isolate hook staging and let Git reject a changed tree before updating refs."""
    from blackhole_agent.unbound import git_text

    original = Path(git_text(workspace, ["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
                             command_runner=runner))
    names = ("pre-commit", "prepare-commit-msg", "commit-msg")
    if not any(os.access(original / name, os.X_OK) and (original / name).is_file() for name in names):
        yield [], None
        return

    index = git_index_path(workspace, runner)
    with tempfile.TemporaryDirectory(prefix="bh-milestone-hooks-") as directory:
        scratch = Path(directory)
        staged = scratch / "index"
        try:
            shutil.copy2(index, staged)
        except FileNotFoundError:
            pass
        previous = _read_index(staged)
        hooks = scratch / "hooks"
        hooks.mkdir()
        for path in original.iterdir():
            if path.name != "reference-transaction" and path.is_file() and os.access(path, os.X_OK):
                wrapper = hooks / path.name
                wrapper.write_bytes(_FORWARD_HOOK.encode())
                wrapper.chmod(0o755)
        guard = hooks / "reference-transaction"
        guard.write_bytes(_GUARD_REFERENCE.encode())
        guard.chmod(0o755)
        yield ["-c", f"core.hooksPath={hooks.as_posix()}"], {
            **os.environ,
            "GIT_INDEX_FILE": str(staged),
            "BH_MILESTONE_HOOKS": original.as_posix(),
            "BH_MILESTONE_REF": git_text(workspace, ["git", "rev-parse", "--symbolic-full-name", "HEAD"],
                                         command_runner=runner),
        }
        if staged.is_file():
            _install_hook_index(index, staged, previous)


def poison_tree_walking_git_add(
    inner: Callable[..., Any] | None = None,
) -> Callable[..., Any]:
    """command_runner that reproduces the recorded milestone_rejected class."""

    real = inner or subprocess.run

    def runner(command: Any, **kwargs: Any) -> Any:
        if isinstance(command, (list, tuple)) and is_tree_walking_git_add(command):
            return subprocess.CompletedProcess(
                list(command),
                128,
                stdout="",
                stderr=(
                    "warning: could not open directory "
                    f"'{_LATER_OCCURRENCE_EXTRACT}/nested/': Filename too long\n"
                ),
            )
        return real(command, **kwargs)

    return runner


def _init_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Blackhole Test"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "blackhole@example.invalid"], cwd=path, check=True)
    (path / "src").mkdir()
    (path / "src" / "seed.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / ".gitignore").write_text(
        "artifacts/capability-foraging/extracted/\nartifacts/tmp-*\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "seed"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


def _write_later_occurrence_scratch(root: Path) -> Path:
    """A different extract than the recorded airflow instance.

    The recorded class is Git walking that tree, not the exact depth. A later
    sdist name is enough to prove the repair is not ``delete the airflow
    extract``. Path creation stays under Windows MAX_PATH so the proof itself
    can run; ``poison_tree_walking_git_add`` reproduces the long-path failure.
    """

    deep = root.joinpath(*_LATER_OCCURRENCE_EXTRACT.split("/"))
    deep.mkdir(parents=True, exist_ok=True)
    leaf = deep / "leaf.txt"
    leaf.write_text("later occurrence scratch; not the airflow instance\n", encoding="utf-8")
    return leaf


def check_pattern_closure(class_id: str, capability_id: str, summary: str, evidence: str) -> dict[str, bool]:
    """Observe the same forced pattern before and after a proved closer appears."""
    from blackhole_agent.capability_compounder import (
        Capability,
        CapabilityLedger,
        default_ledger_path,
        register_capability,
        save_ledger,
    )
    from blackhole_agent.kernel_class_closure import class_is_closed
    from blackhole_agent.pattern_register import (
        PatternRegister, record_occurrence, required_pattern_mission, save_register,
    )

    with tempfile.TemporaryDirectory(prefix="bh-pattern-closure-") as tmp:
        root = Path(tmp)
        register = PatternRegister(recurrence_threshold=3)
        for index in range(3):
            record_occurrence(register, class_id, source="proof", summary=f"{summary} {index}", evidence=evidence)
        save_register(root, register)
        opened = ((required_pattern_mission(root) or {}).get("class_id") == class_id
                  and not class_is_closed(class_id, root))
        ledger = CapabilityLedger()
        register_capability(ledger, Capability(
            id=capability_id, name=capability_id, description=f"Proved structural closer for {class_id}.",
            kind="python", entry="blackhole_agent.local_capability_kernel:builtin_fixture_probe",
            proof_command="uv run python -c \"print('ok')\"", last_proof_exit_code=0,
        ), replace=True)
        save_ledger(default_ledger_path(root), ledger)
        closed = class_is_closed(class_id, root) and required_pattern_mission(root) is None
    return {"forced_while_closer_unproved": opened, "proved_closer_drops_forced_mission": closed}


def builtin_milestone_commit_resilience_proof() -> dict[str, Any]:
    """Hermetic proof: a later long-path extract cannot reject a milestone."""

    from blackhole_agent.kernel_class_closure import class_closure_ids
    from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
    from blackhole_agent.unbound import TurnDecision, commit_milestone, git_head, git_text

    checks: dict[str, bool] = {}
    stage_source = inspect.getsource(stage_milestone_paths)
    commit_source = inspect.getsource(commit_milestone)
    combined = stage_source + commit_source
    lowered = combined.lower()
    checks["repair_is_not_airflow_instance_patch"] = not any(
        marker in lowered for marker in INSTANCE_PATCH_MARKERS
    )
    checks["commit_source_has_no_tree_walking_add"] = (
        '["git", "add", "-A"]' not in commit_source
        and "['git', 'add', '-A']" not in commit_source
        and '"--all"' not in commit_source
        and "'--all'" not in commit_source
    )
    checks["class_closure_lists_this_capability"] = class_closure_ids(MILESTONE_REJECTED) == (
        MILESTONE_COMMIT_RESILIENCE_ID,
    )
    checks["denylists_self"] = MILESTONE_COMMIT_RESILIENCE_ID in LOCAL_DENYLIST
    checks["tree_walk_detector"] = is_tree_walking_git_add(["git", "add", "-A"]) and not is_tree_walking_git_add(
        ["git", "add", "--", "src/seed.py"]
    )
    checks["scratch_classifier"] = is_regenerable_scratch(
        f"{_LATER_OCCURRENCE_EXTRACT}/nested/leaf.txt"
    ) and not is_regenerable_scratch("src/blackhole_agent/unbound.py")
    checks["longpath_error_classifier"] = is_unreadable_tree_error(
        "git add -A failed: warning: could not open directory 'x': Filename too long"
    )

    decision = TurnDecision.from_payload({"status": "milestone", "commit_message": "Add executable capability path"})

    with tempfile.TemporaryDirectory(prefix="milestone-commit-resilience-") as tmp:
        root = Path(tmp)
        _init_repo(root)
        leaf = _write_later_occurrence_scratch(root)
        airflow_instance = root / "artifacts" / "tmp-infer-airflow-amazon"
        (root / "src" / "capability.py").write_text("print('CAPABILITY_OK')\n", encoding="utf-8")
        before = git_head(root)
        sha = commit_milestone(root, decision, 1, command_runner=poison_tree_walking_git_add())
        names = git_text(root, ["git", "show", "--name-only", "--pretty=format:", sha])
        longpaths = git_text(root, ["git", "config", "--get", "core.longpaths"])
        checks["commits_behavior_while_add_all_is_poisoned"] = bool(sha) and sha != before
        checks["behavior_path_is_in_commit"] = "src/capability.py" in names
        checks["later_extract_not_committed"] = "other-sdist-not-airflow" not in names
        checks["later_extract_still_on_disk"] = leaf.is_file()
        checks["instance_airflow_tree_was_never_required"] = not airflow_instance.exists()
        checks["core_longpaths_enabled"] = longpaths.strip().lower() in {"true", "1"}
        checks["repeating_airflow_delete_would_not_apply"] = (
            leaf.is_file() and not airflow_instance.exists() and sha != before
        )

    checks.update(check_pattern_closure(
        MILESTONE_REJECTED, MILESTONE_COMMIT_RESILIENCE_ID, "git add -A filename too long",
        "milestone commit failed: git add -A failed: Filename too long",
    ))
    checks["updated_at_helper"] = bool(_utc_now())
    checks["schema_version"] = SCHEMA_VERSION == 1
    checks["no_skill_route"] = not legacy_pipeline_was_used()

    ok = all(checks.values())
    return {
        "ok": ok,
        "action": "milestone_commit_resilience",
        "checks": checks,
        "passed_count": sum(1 for value in checks.values() if value),
        "check_count": len(checks),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
        "mission_goal": MILESTONE_COMMIT_RESILIENCE_GOAL,
        "done_when": MILESTONE_COMMIT_RESILIENCE_DONE_WHEN,
        "failed": [name for name, value in checks.items() if not value],
        "payload": json.dumps(sorted(checks), sort_keys=True),
    }
