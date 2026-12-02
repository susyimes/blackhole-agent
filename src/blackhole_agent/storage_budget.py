"""Shared logical-byte budget for Blackhole-owned local storage.

One budget covers the main repository, managed mission directories, and
temporary outputs or provider sessions positively attributable to Blackhole.
The 30 GiB cap and 24 GiB preventive mark are operator policy, not an
operating-system quota: a fresh measurement is required before the cap can
be reported as satisfied.

Sizes are logical file lengths (``st_size``). Directory junctions and
symlinks are not followed. Their targets are listed and are never reported
as zero bytes. Hard links can be counted once per directory entry.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from blackhole_agent.revision_checkout import parse_worktrees

POLICY_ID = "BA_LOCAL_STORAGE_BUDGET_V1"
SCHEMA_VERSION = 1
SIZE_KIND = "logical_file_size"
CAP_BYTES = 32_212_254_720
PREVENTIVE_BYTES = 25_769_803_776
DEFAULT_LOG_TAIL_BYTES = 65_536
# Checkout sha this process last bound to the storage gate. Empty means the
# import never recorded one. Publication fast-forwards main before the next
# mission create, so a gate loaded at another sha has to be reimported even
# when that create does not itself move HEAD.
LOADED_CONTROLLER_SHA = ""
_REPARSE = 0x400
_REPRO_DIRS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "htmlcov"}
)
_REPRO_SUFFIXES = frozenset({".pyc", ".pyo"})
_PROTECTED_PARTS = frozenset({".git", ".venv"})
_PROTECTED_NAMES = frozenset(
    {".env", "credentials.json", "credentials", "secrets.json", "id_rsa", "id_ed25519"}
)
_SAMPLE_LIMIT = 20


@dataclass(frozen=True)
class BudgetPolicy:
    """Byte thresholds. Tests pass a small policy; production uses 24/30 GiB."""

    cap_bytes: int = CAP_BYTES
    preventive_bytes: int = PREVENTIVE_BYTES
    log_tail_bytes: int = DEFAULT_LOG_TAIL_BYTES

    def __post_init__(self) -> None:
        if self.cap_bytes < 1 or self.preventive_bytes < 1 or self.log_tail_bytes < 1:
            raise ValueError("budget thresholds must be positive")
        if self.preventive_bytes > self.cap_bytes:
            raise ValueError("preventive threshold cannot exceed the cap")


def _matching_children(
    directory: Path, matches: Callable[[str], bool], errors: list[dict[str, str]] | None,
) -> list[Path]:
    try:
        with os.scandir(directory) as entries:
            return [Path(entry.path) for entry in entries if matches(entry.name)]
    except FileNotFoundError:
        pass  # A namespace with no directory has no children.
    except OSError as exc:
        if errors is not None:
            errors.append({"path": str(directory), "reason": str(exc)})
    return []


def default_ba_roots(repo_path: Path, *, errors: list[dict[str, str]] | None = None) -> list[Path]:
    """The required repository and its existing managed worktree directories."""
    repo = Path(os.path.abspath(repo_path))
    managed = _matching_children(
        repo.parent, lambda name: name.startswith(f".{repo.name}-") and name.endswith("-worktrees"), errors,
    )
    roots = [repo, *managed]
    try:
        try:
            (repo / ".git").lstat()
        except FileNotFoundError:
            return roots
        for record in _registered_worktrees(repo):
            path = Path(record["worktree"])
            # create_mission always uses the mission ID as the checkout basename.
            if not re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", path.name) or any(_inside(root, path) for root in roots):
                continue
            if "prunable" in record and not os.path.lexists(path):
                continue
            if _reparse_between(path.anchor, str(path)):
                raise ValueError(f"registered mission checkout crosses a reparse point: {path}")
            roots.append(path)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if errors is not None:
            errors.append({"path": str(repo), "reason": str(error)})
    return roots


# Discovery and reclamation share the same names for owned TEMP children.
_MEASURED_TEMP_PREFIXES = ("blackhole-", "bh-", "ba-")


def _measured_temp_name(name: str) -> bool:
    return str(name or "").lower().startswith(_MEASURED_TEMP_PREFIXES)


def discover_attributable_roots(*, errors: list[dict[str, str]] | None = None) -> list[Path]:
    """Owned TEMP children and provider sessions. Native sessions are measurement-only."""
    found: list[Path] = []
    temp = os.environ.get("TEMP") or os.environ.get("TMP")
    if temp and not _is_reparse(temp):
        found.extend(_matching_children(Path(temp), _measured_temp_name, errors))
    sessions = Path.home() / ".grok" / "sessions"
    if not _is_reparse(str(sessions)):
        found.extend(_matching_children(
            sessions, lambda name: "blackhole-agent" in urllib.parse.unquote(name).lower(), errors,
        ))
    return found


def _record_unmeasured(measured: dict[str, Any], issues: list[dict[str, str]]) -> None:
    if issues:
        measured["complete"] = False
        measured["unmeasured_owned_count"] += len(issues)
        measured["unmeasured_owned"] = (measured["unmeasured_owned"] + issues)[:_SAMPLE_LIMIT]


@dataclass(frozen=True)
class RepositoryStorage:
    """A discoverable storage scope. The repository itself is always required."""

    repo: Path
    include_attributable: bool = True

    def discover(self, errors: list[dict[str, str]]) -> list[Path]:
        roots = default_ba_roots(self.repo, errors=errors)
        if self.include_attributable:
            roots.extend(discover_attributable_roots(errors=errors))
        return roots

    def _inventory(self, errors: list[dict[str, str]]) -> dict[Path, tuple[int, int] | None]:
        inventory = {}
        for path in self.discover(errors):
            try:
                info = path.lstat()
                inventory[path] = (info.st_dev, info.st_ino)
            except FileNotFoundError:
                inventory[path] = None  # The walk and the next discovery must account for its disappearance.
            except OSError as exc:
                inventory[path] = None
                errors.append({"path": str(path), "reason": str(exc)})
        return inventory

    def measure(self) -> dict[str, Any]:
        """Require matching directory inventories around the walk. Retry once on churn."""
        errors: list[dict[str, str]] = []
        inventory = self._inventory(errors)
        for attempt in range(2):
            measured = measure_roots(list(inventory))
            if any(_norm(item["root"]) == _norm(self.repo) for item in measured["nested_roots"]):
                # Its bytes are already counted under the enclosing root. Price the checkout separately.
                checkout = measured["nested_checkout"] = _measure_stable([self.repo])[0]
                _record_unmeasured(measured, checkout["unmeasured_owned"])
            if errors:
                break
            current = self._inventory(errors)
            if errors or (inventory == current and measured["complete"]):
                break
            if attempt == 0:
                inventory = current
            else:
                changed = {path for path, _ in inventory.items() ^ current.items()}
                errors.extend(
                    {"path": str(path), "reason": "storage roots changed during rescan"} for path in sorted(changed)
                )
        _record_unmeasured(measured, errors)
        return measured


def measure_roots(roots: Sequence[Path | str] | RepositoryStorage) -> dict[str, Any]:
    """Sum logical sizes of regular files. Reparse points are not followed."""

    if isinstance(roots, RepositoryStorage):
        return roots.measure()
    declared = {Path(os.path.abspath(root)): Path(root) for root in roots}
    top_level: list[Path] = []
    nested: list[dict[str, str]] = []
    for path, root in declared.items():
        container = next((declared[p] for p in reversed(path.parents) if p in declared), None)
        if container is not None:
            nested.append({"root": str(root), "nested_in": str(container), "outcome": "skipped_nested"})
        else:
            top_level.append(root)
    per_root = _measure_stable(top_level)
    logical = sum(int(item["logical_bytes"]) for item in per_root)
    files = sum(int(item["file_count"]) for item in per_root)
    unmeasured = [row for item in per_root for row in item["unmeasured_owned"]]
    reparses = [row for item in per_root for row in item["reparse_not_followed"]]
    return {
        "size_kind": SIZE_KIND,
        "logical_bytes": logical,
        "file_count": files,
        "complete": not unmeasured,
        "declared_roots": [str(root) for root in declared.values()],
        "roots": per_root,
        "nested_roots": nested,
        "unmeasured_owned_count": len(unmeasured),
        "unmeasured_owned": unmeasured[:_SAMPLE_LIMIT],
        "reparse_not_followed_count": len(reparses),
        "reparse_not_followed": reparses[:_SAMPLE_LIMIT],
        "honesty": (
            "logical file sizes of regular files; reparse targets were not followed "
            "and are not reported as zero bytes; not an operating-system disk quota"
        ),
    }


def govern_expansion(
    roots: Sequence[Path | str] | RepositoryStorage,
    *,
    additional_bytes: int | None = 0,
    policy: BudgetPolicy | None = None,
    closed_logs: Sequence[Path | str] = (),
    scratch_dirs: Sequence[Path | str] = (),
    active_paths: Sequence[Path | str] = (),
    receipt_path: Path | str | None = None,
    already_measured: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure, reclaim only named expendable targets when required, then authorize.

    Housekeeping runs when the measured lower bound is already at the preventive
    threshold, or when the next addition would meet or cross the cap. Explicit
    paths are validated again immediately before each rotation or delete. A
    broad root, ``.git``, credentials, active paths, and reparse points are
    not removed. An incomplete measurement refuses expansion and does not
    report the cap as satisfied. ``already_measured`` skips the first walk when
    the caller measured the same roots and has not changed them.
    """

    chosen = policy or BudgetPolicy()
    if additional_bytes is not None and additional_bytes < 0:
        raise ValueError("additional_bytes cannot be negative")
    before = already_measured if already_measured is not None else measure_roots(roots)
    needs_housekeeping = _needs_housekeeping(before, additional_bytes or 0, chosen)
    actions: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if before["complete"] and needs_housekeeping and (closed_logs or scratch_dirs):
        actions, skipped = _maintain(
            before,
            closed_logs=closed_logs,
            scratch_dirs=scratch_dirs,
            active_paths=active_paths,
            tail_bytes=chosen.log_tail_bytes,
        )
        after = measure_roots(roots)
    else:
        after = before
    allowed, reason, cap_satisfied = _authorize(after, additional_bytes, chosen)
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "policy": POLICY_ID,
        "size_kind": SIZE_KIND,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "cap_bytes": chosen.cap_bytes,
        "preventive_bytes": chosen.preventive_bytes,
        "log_tail_bytes": chosen.log_tail_bytes,
        "roots": after["declared_roots"] if isinstance(roots, RepositoryStorage) else [str(Path(root)) for root in roots],
        "bytes_before": int(before["logical_bytes"]),
        "bytes_after": int(after["logical_bytes"]),
        "file_count_before": int(before["file_count"]),
        "file_count_after": int(after["file_count"]),
        "measurement_before": _compact_measurement(before),
        "measurement_after": _compact_measurement(after),
        "cleanup_targets": actions,
        "skipped": skipped,
        "expansion": {
            "allowed": allowed,
            "reason": reason,
            "additional_bytes": additional_bytes,
            "cap_satisfied": cap_satisfied,
        },
        "honesty": after["honesty"],
    }
    if isinstance(roots, RepositoryStorage):
        receipt["root_scope"] = "shared" if roots.include_attributable else "checkouts"
    if receipt_path is not None:
        _write_receipt(Path(receipt_path), receipt)
    return receipt


class StorageBudgetRefusal(RuntimeError):
    """The receipt explains a capacity refusal, incomplete inventory, or unknown checkout price."""

    def __init__(self, reason: str, receipt: dict[str, Any]) -> None:
        self.reason = str(reason or "refused")
        self.receipt = receipt
        logical = receipt.get("bytes_after")
        cap = receipt.get("cap_bytes")
        super().__init__(
            f"storage budget refused mission worktree: {self.reason} "
            f"(logical_bytes={logical} cap_bytes={cap})"
        )


def mission_checkout_roots(repo_path: Path) -> list[Path]:
    """Return checkout roots for callers pricing a new worktree."""
    return default_ba_roots(Path(repo_path))


# Authorization keeps the newest completed checkout even below the preventive
# line because the launcher disables publication-time reclamation.
BUDGET_RECLAIM_KEEP_RECENT = 1


def checkout_growth_bytes(measurement: dict[str, Any], repo_path: Path) -> int:
    """Recover the controller-based projection in legacy receipts without a target revision."""

    repo_abs = os.path.abspath(repo_path)
    items = measurement.get("roots") or []
    if measurement.get("nested_checkout"):
        items = [measurement["nested_checkout"], *items]
    for item in items:
        if os.path.abspath(str(item.get("root") or "")) != repo_abs:
            continue
        total = int(item.get("logical_bytes") or 0)
        git_bytes = 0
        for child in item.get("top_children") or []:
            if str(child.get("name") or "") == ".git":
                git_bytes = int(child.get("logical_bytes") or 0)
                break
        return max(0, total - git_bytes)
    return 0


def _remote_lineage_refs(repo: Path) -> tuple[str, ...]:
    """Prefer ``origin/main`` so a local-only commit is not treated as published."""

    completed = subprocess.run(
        ["git", "rev-parse", "--verify", "--end-of-options", "refs/remotes/origin/main"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode == 0 and (completed.stdout or "").strip():
        return ("origin/main",)
    return ("main",)


def _compact_worktree_reclaim(report: dict[str, Any]) -> dict[str, Any]:
    reclaimed: list[dict[str, Any]] = []
    commands: list[list[str]] = []
    for item in report.get("reclaimed") or []:
        if not isinstance(item, dict):
            continue
        command = [str(part) for part in item.get("remove_command") or []]
        row = {key: item.get(key) for key in ("mission_id", "workspace", "removed")}
        if item.get("evidence_path"):
            row["evidence_path"] = item["evidence_path"]
        reclaimed.append({**row, "remove_command": command})
        if command:
            commands.append(command)
    kept = [
        {"mission_id": item.get("mission_id"), "reason": item.get("reason")}
        for item in report.get("kept") or []
        if isinstance(item, dict)
    ]
    return {
        "ok": report.get("ok"),
        "force_removal": report.get("force_removal"),
        "keep_recent": report.get("keep_recent"),
        "ancestor_refs": list(report.get("ancestor_refs") or []),
        "reclaimed": reclaimed,
        "remove_commands": commands,
        "kept": kept,
        "errors": list(report.get("errors") or []),
    }


def reclaim_completed_for_budget(repo_path: Path) -> dict[str, Any]:
    """Remove verified completed worktrees, keeping the newest clean one.

    Uses ``reclaim_mission_worktrees``, which refuses ``--force``. Dirty,
    active, blocked, in-use, and unpublished checkouts stay.
    """

    from blackhole_agent.unbound import reclaim_mission_worktrees

    return reclaim_mission_worktrees(
        Path(repo_path),
        ancestor_refs=_remote_lineage_refs(Path(repo_path)),
        keep_recent=BUDGET_RECLAIM_KEEP_RECENT,
        delete_branches=False,
    )


def _checkout_cleanup_targets(compact: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for item in compact["reclaimed"]:
        if item["removed"] is True:
            target = {
                "path": item["workspace"], "action": "git_worktree_remove", "outcome": "removed",
                "mission_id": item["mission_id"], "command": item["remove_command"], "force": False,
            }
            if "evidence_path" in item:
                target["evidence_path"] = item["evidence_path"]
            yield target


def _read_storage_receipt(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _receipt_measure_roots(receipt: dict[str, Any], repo: Path) -> list[Path] | RepositoryStorage:
    """Rediscover live scopes. Legacy receipts retain their explicitly recorded scope."""
    scope = receipt.get("root_scope")
    if scope in ("shared", "checkouts"):
        return RepositoryStorage(repo, include_attributable=scope == "shared")
    listed = receipt.get("roots")
    if isinstance(listed, list):
        paths = [Path(str(item).strip()) for item in listed if str(item or "").strip()]
        if paths:
            return paths
    return mission_checkout_roots(repo)


def _measurement_child_names(block: Any) -> set[str]:
    names: set[str] = set()
    if not isinstance(block, dict):
        return names
    for root in block.get("roots") or []:
        if not isinstance(root, dict):
            continue
        for child in root.get("top_children") or []:
            if isinstance(child, dict) and child.get("name"):
                names.add(str(child["name"]))
    return names


def _receipt_still_counts_removed_checkout(receipt: dict[str, Any]) -> bool:
    """True when a removed checkout is gone on disk but the after-figure still counts it.

    The 2026-11-01 23:47 receipt records the removals, then leaves
    ``bytes_after`` equal to ``bytes_before`` and ``expansion.additional_bytes``
    at 0 while ``measurement_after`` still names those directories.
    """

    record = receipt.get("worktree_reclaim")
    if not isinstance(record, dict):
        return False
    removed_names: list[str] = []
    for item in record.get("reclaimed") or []:
        if not isinstance(item, dict) or item.get("removed") is not True:
            continue
        workspace = str(item.get("workspace") or "")
        if not workspace or os.path.exists(workspace):
            continue
        removed_names.append(Path(workspace).name)
    if not removed_names:
        return False
    names = _measurement_child_names(receipt.get("measurement_after"))
    if not names:
        names = _measurement_child_names(receipt.get("measurement_before"))
    if any(name in names for name in removed_names):
        return True
    expansion = receipt.get("expansion") if isinstance(receipt.get("expansion"), dict) else {}
    additional = int(expansion.get("additional_bytes") or 0)
    before = receipt.get("bytes_before")
    after = receipt.get("bytes_after")
    return additional == 0 and before is not None and before == after


def _refresh_receipt_after_checkout_reclaim(repo: Path, receipt: dict[str, Any]) -> None:
    """Remeasure existing storage and retain the creator's immutable target quote."""

    roots = _receipt_measure_roots(receipt, repo)
    after = measure_roots(roots)
    expansion = receipt.get("expansion")
    if not isinstance(expansion, dict):
        expansion = {}
    growth = expansion.get("additional_bytes") if "checkout_commit" in expansion else checkout_growth_bytes(after, repo)
    if type(growth) is not int or growth < 0:
        growth = None
    cap = int(receipt.get("cap_bytes") or CAP_BYTES)
    preventive = int(receipt.get("preventive_bytes") or PREVENTIVE_BYTES)
    if preventive > cap:
        preventive = cap
    if cap < 1 or preventive < 1:
        cap = CAP_BYTES
        preventive = PREVENTIVE_BYTES
    policy = BudgetPolicy(cap_bytes=cap, preventive_bytes=preventive)
    allowed, reason, cap_satisfied = _authorize(after, growth, policy)
    if "bytes_before" not in receipt and receipt.get("bytes_after") is not None:
        receipt["bytes_before"] = receipt.get("bytes_after")
    if "file_count_before" not in receipt and receipt.get("file_count_after") is not None:
        receipt["file_count_before"] = receipt.get("file_count_after")
    receipt["bytes_after"] = int(after["logical_bytes"])
    receipt["file_count_after"] = int(after["file_count"])
    receipt["measurement_after"] = _compact_measurement(after)
    receipt["roots"] = after["declared_roots"]
    receipt["timestamp"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    receipt["honesty"] = after["honesty"]
    receipt["size_kind"] = after["size_kind"]
    receipt["cap_bytes"] = policy.cap_bytes
    receipt["preventive_bytes"] = policy.preventive_bytes
    receipt["expansion"] = {
        **expansion,
        "allowed": allowed,
        "reason": reason,
        "additional_bytes": growth,
        "cap_satisfied": cap_satisfied,
    }


def reclaim_published_checkouts_on_turn(repo_path: Path) -> dict[str, Any]:
    """Finish missing reclamation and repair stale usage totals in earlier controller receipts."""

    repo = Path(repo_path)
    receipt_path = repo / ".blackhole-agent" / "unbound" / "storage-budget.json"
    existing = _read_storage_receipt(receipt_path)
    recorded = existing.get("worktree_reclaim")
    if isinstance(recorded, dict):
        if _receipt_still_counts_removed_checkout(existing):
            _refresh_receipt_after_checkout_reclaim(repo, existing)
            _write_receipt(receipt_path, existing)
        refreshed = existing.get("worktree_reclaim")
        return refreshed if isinstance(refreshed, dict) else recorded
    report = reclaim_completed_for_budget(repo)
    compact = _compact_worktree_reclaim(report)
    receipt = _read_storage_receipt(receipt_path)
    receipt["worktree_reclaim"] = compact
    targets = [item for item in receipt.get("cleanup_targets") or [] if isinstance(item, dict)]
    targets.extend(_checkout_cleanup_targets(compact))
    receipt["cleanup_targets"] = targets
    supervisor = reclaim_supervisor_evolution_checkouts(repo, record_receipt=False)
    _merge_supervisor_reclaim(receipt, supervisor)
    _refresh_receipt_after_checkout_reclaim(repo, receipt)
    _write_receipt(receipt_path, receipt)
    return compact


def supervisor_evolution_parent(repo_path: Path) -> Path:
    """Sibling directory that holds supervisor evolution checkouts.

    ``default_ba_roots`` already counts ``.{repo}-blackhole-worktrees``.
    Mission reclaim only visits ``.{repo}-unbound-worktrees``.
    """

    repo = Path(repo_path).resolve()
    return repo.parent / f".{repo.name}-blackhole-worktrees"


def _registered_worktrees(repo: Path, runner: Callable[..., Any] = subprocess.run) -> list[dict[str, str]]:
    result = runner(["git", "worktree", "list", "--porcelain", "-z"], cwd=repo, capture_output=True,
                    timeout=30, check=True)
    return parse_worktrees(os.fsdecode(result.stdout))


def reclaim_supervisor_evolution_checkouts(
    repo_path: Path,
    *,
    ancestor_refs: Sequence[str] | None = None,
    command_runner: Any = None,
    dry_run: bool = False,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Remove clean supervisor checkouts whose commits are already published.

    The storage budget counts ``.{repo}-blackhole-worktrees``, and mission
    reclaim never opens that directory. A checkout is removed only when it is
    a registered git worktree strictly inside that directory, its HEAD and
    branch tip are contained in the verified remote lineage, and tracked,
    untracked, and ignored files hold no unique work. Removal is
    ``git worktree remove`` without ``--force``. Dirty checkouts, unpublished
    commits, in-use directories, reparse points, unregistered children, and
    unbound mission checkouts stay on disk.
    """

    from blackhole_agent.worktree_reclaim_verify import (
        assess_worktree_removal,
        directory_in_use,
        git_worktree_remove_command,
    )

    repo = Path(repo_path).resolve()
    parent = supervisor_evolution_parent(repo)
    runner = command_runner or subprocess.run
    refs = tuple(ancestor_refs) if ancestor_refs is not None else _remote_lineage_refs(repo)
    report: dict[str, Any] = {
        "ok": True,
        "action": "supervisor_evolution_reclaim",
        "dry_run": dry_run,
        "force_removal": False,
        "ancestor_refs": list(refs),
        "parent": str(parent),
        "scanned": 0,
        "reclaimed": [],
        "kept": [],
        "errors": [],
    }
    if not parent.is_dir() or _is_reparse(str(parent)):
        if record_receipt:
            _record_supervisor_reclaim(repo, report)
        return report

    try:
        records = _registered_worktrees(repo, runner)
    except (OSError, subprocess.SubprocessError) as error:
        report["ok"] = False
        report["errors"].append({"error": (os.fsdecode(getattr(error, "stderr", None) or b"") or str(error))[:400]})
        if record_receipt:
            _record_supervisor_reclaim(repo, report)
        return report

    registered: dict[str, dict[str, str]] = {}
    for record in records:
        workspace = Path(record["worktree"])
        if _is_reparse(str(workspace)):
            report["kept"].append({"workspace": str(workspace), "reason": "reparse_point_present"})
            continue
        try:
            if not _strictly_inside(parent, workspace):
                continue
        except OSError:
            report["kept"].append({"workspace": str(workspace), "reason": "outside_owned_root"})
            continue
        registered[_norm(workspace)] = record

    try:
        children = list(parent.iterdir())
    except OSError as error:
        report["ok"] = False
        report["errors"].append({"error": str(error)[:400]})
        if record_receipt:
            _record_supervisor_reclaim(repo, report)
        return report

    for child in children:
        report["scanned"] += 1
        if _is_reparse(str(child)):
            report["kept"].append({"workspace": str(child), "reason": "reparse_point_present"})
            continue
        record = registered.get(_norm(child))
        if record is None:
            report["kept"].append({"workspace": str(child), "reason": "not_a_registered_worktree"})
            continue
        head = record.get("HEAD", "")
        branch = str(record.get("branch") or "")
        assessment = assess_worktree_removal(
            repo,
            child,
            branch=branch,
            milestone_head=head,
            ancestor_refs=refs,
            command_runner=runner,
            managed_parent=parent,
        )
        if not assessment.removable:
            report["kept"].append(
                {"workspace": str(child), "reason": assessment.reason or "not_removable", "head": head, "branch": branch}
            )
            continue
        entry: dict[str, Any] = {
            "workspace": str(child),
            "head": head,
            "branch": branch,
            "force": False,
        }
        if dry_run:
            entry["removed"] = False
            entry["reason"] = "dry_run"
            report["reclaimed"].append(entry)
            continue
        in_use = directory_in_use(child)
        if in_use:
            report["kept"].append({"workspace": str(child), "reason": in_use, "head": head, "branch": branch})
            continue
        confirmed = assess_worktree_removal(
            repo,
            child,
            branch=branch,
            milestone_head=head,
            ancestor_refs=refs,
            command_runner=runner,
            managed_parent=parent,
        )
        if not confirmed.removable or confirmed.stale_published_tree:
            report["kept"].append(
                {
                    "workspace": str(child),
                    "reason": confirmed.reason or "stale_supervisor_tree_not_removed_by_git",
                    "head": head,
                    "branch": branch,
                }
            )
            continue
        command = git_worktree_remove_command(child)
        entry["remove_command"] = command
        if "--force" in command or "-f" in command:
            report["kept"].append({"workspace": str(child), "reason": "force_removal_refused"})
            continue
        try:
            removed = runner(
                command,
                cwd=repo,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=600,
            )
        except subprocess.TimeoutExpired as error:
            report["ok"] = False
            report["errors"].append({"workspace": str(child), "error": str(error)[:400], "timed_out": True})
            report["kept"].append({"workspace": str(child), "reason": "remove_timed_out"})
            continue
        if getattr(removed, "returncode", 1) != 0:
            report["ok"] = False
            detail = (getattr(removed, "stderr", "") or getattr(removed, "stdout", "") or "remove failed")[:400]
            report["errors"].append({"workspace": str(child), "error": detail})
            report["kept"].append({"workspace": str(child), "reason": "remove_failed", "error": detail})
            continue
        entry["removed"] = True
        report["reclaimed"].append(entry)

    if record_receipt:
        _record_supervisor_reclaim(repo, report)
    return report


def _merge_supervisor_reclaim(receipt: dict[str, Any], report: dict[str, Any]) -> None:
    if int(report.get("scanned") or 0) < 1 and not report.get("reclaimed") and not report.get("errors"):
        return
    receipt["supervisor_worktree_reclaim"] = {
        "ok": report.get("ok"),
        "force_removal": False,
        "dry_run": report.get("dry_run"),
        "parent": report.get("parent"),
        "ancestor_refs": list(report.get("ancestor_refs") or []),
        "scanned": report.get("scanned"),
        "reclaimed": list(report.get("reclaimed") or []),
        "kept": list(report.get("kept") or []),
        "errors": list(report.get("errors") or []),
    }
    targets = [item for item in receipt.get("cleanup_targets") or [] if isinstance(item, dict)]
    for item in report.get("reclaimed") or []:
        if not isinstance(item, dict) or item.get("removed") is not True:
            continue
        targets.append(
            {
                "path": item.get("workspace"),
                "action": "git_worktree_remove",
                "outcome": "removed",
                "command": item.get("remove_command"),
                "force": False,
            }
        )
    receipt["cleanup_targets"] = targets


def _record_supervisor_reclaim(repo: Path, report: dict[str, Any]) -> None:
    path = repo / ".blackhole-agent" / "unbound" / "storage-budget.json"
    receipt = _read_storage_receipt(path)
    _merge_supervisor_reclaim(receipt, report)
    if "supervisor_worktree_reclaim" not in receipt and int(report.get("scanned") or 0) < 1:
        return
    _write_receipt(path, receipt)


def authorization_measurement_roots(repo_path: Path) -> list[Path]:
    """List the roots currently attributed to this repository."""
    return RepositoryStorage(repo_path).discover([])


ABANDONED_TEMP_MIN_AGE_SECONDS = 24 * 60 * 60


def _active_temp(path: str, active: Sequence[str]) -> bool:
    for item in active:
        if _norm(path) == _norm(item) or _strictly_inside(item, path) or _strictly_inside(path, item):
            return True
    return False


def _newest_mtime_or_refusal(root: str) -> tuple[float | None, str]:
    """Newest mtime in one tree, or a reason the tree must not be removed.

    A reparse point anywhere in the tree refuses the whole directory. The
    walk does not follow it, and the caller must not delete around it.
    """

    newest: float | None = None
    stack = [root]
    while stack:
        current = stack.pop()
        if _is_reparse(current):
            return None, "reparse point is not removed"
        try:
            st = os.lstat(current)
        except OSError as exc:
            return None, str(exc)
        newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
        if not stat.S_ISDIR(st.st_mode):
            continue
        try:
            iterator = os.scandir(current)
        except OSError as exc:
            return None, str(exc)
        with iterator:
            for entry in iterator:
                stack.append(entry.path)
    return newest, ""


def _remove_owned_tree(root: str) -> None:
    """Delete a tree that was just proven to contain no reparse points."""

    entries: list[tuple[str, bool]] = []
    stack = [root]
    while stack:
        current = stack.pop()
        if _is_reparse(current):
            raise OSError(f"reparse point appeared during removal: {current}")
        st = os.lstat(current)
        is_dir = stat.S_ISDIR(st.st_mode)
        entries.append((current, is_dir))
        if not is_dir:
            continue
        with os.scandir(current) as iterator:
            for entry in iterator:
                stack.append(entry.path)
    for path, is_dir in reversed(entries):
        if _is_reparse(path):
            raise OSError(f"reparse point appeared during removal: {path}")
        if is_dir:
            os.rmdir(path)
            continue
        try:
            os.chmod(path, stat.S_IWRITE)
        except OSError:
            pass
        os.remove(path)


def reclaim_abandoned_attributable_temps(
    temp_root: Path | str,
    *,
    now: float | None = None,
    minimum_age_seconds: int = ABANDONED_TEMP_MIN_AGE_SECONDS,
    active_paths: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Remove old Blackhole temp directories that are direct children of one root.

    Eligible names are the ones measurement counts: ``blackhole-``, ``bh-``,
    and ``ba-``. A directory newer than the retention window, listed as active,
    or containing a reparse point stays. Unrelated names are not inspected
    for deletion.
    """

    root = os.path.abspath(temp_root)
    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if minimum_age_seconds < 0:
        raise ValueError("minimum_age_seconds cannot be negative")
    if not os.path.isdir(root) or _is_reparse(root):
        return {
            "removed": removed,
            "skipped": [{"path": root, "reason": "temporary root is missing or a reparse point"}],
        }
    moment = time.time() if now is None else float(now)
    active = [os.path.abspath(path) for path in active_paths]
    try:
        children = list(os.scandir(root))
    except OSError as exc:
        return {"removed": removed, "skipped": [{"path": root, "reason": str(exc)}]}
    for entry in children:
        if not _measured_temp_name(entry.name):
            continue
        path = os.path.abspath(entry.path)
        if _norm(os.path.dirname(path)) != _norm(root):
            skipped.append({"path": path, "reason": "not a direct child of the temporary root"})
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            skipped.append({"path": path, "reason": str(exc)})
            continue
        if not is_dir:
            skipped.append({"path": path, "reason": "not a directory"})
            continue
        if _is_reparse(path) or _active_temp(path, active):
            skipped.append(
                {
                    "path": path,
                    "reason": "reparse point is not removed" if _is_reparse(path) else "path is active",
                }
            )
            continue
        newest, reason = _newest_mtime_or_refusal(path)
        if reason or newest is None or (moment - newest) < minimum_age_seconds:
            skipped.append(
                {
                    "path": path,
                    "reason": reason or "newer than the retention window",
                }
            )
            continue
        if (
            _is_reparse(path)
            or _active_temp(path, active)
            or _norm(os.path.dirname(path)) != _norm(root)
            or not _measured_temp_name(Path(path).name)
        ):
            skipped.append({"path": path, "reason": "ownership changed before removal"})
            continue
        try:
            _remove_owned_tree(path)
        except OSError as exc:
            skipped.append({"path": path, "reason": str(exc)})
            continue
        removed.append({"path": path, "outcome": "removed"})
    return {"removed": removed, "skipped": skipped}


def reclaim_process_attributable_temps(
    *,
    active_paths: Sequence[Path | str] = (),
    now: float | None = None,
    minimum_age_seconds: int = ABANDONED_TEMP_MIN_AGE_SECONDS,
) -> dict[str, Any]:
    """Reclaim abandoned temps under the process TEMP or TMP directory."""

    temp = os.environ.get("TEMP") or os.environ.get("TMP") or ""
    if not temp:
        return {"removed": [], "skipped": [{"path": "", "reason": "TEMP is unset"}]}
    return reclaim_abandoned_attributable_temps(
        temp,
        now=now,
        minimum_age_seconds=minimum_age_seconds,
        active_paths=active_paths,
    )


def unavailable_checkout_blobs(repo: Path, commit: str, *, env: dict[str, str] | None = None) -> dict[str, str]:
    """List every path with a missing blob. Propagate errors reading the tree itself."""
    offline = {**(os.environ if env is None else env), "GIT_NO_LAZY_FETCH": "1"}
    listing = subprocess.check_output(["git", "ls-tree", "-rlz", commit], cwd=repo,
                                      stderr=subprocess.PIPE, timeout=120, env=offline)
    unavailable = {}
    for entry in listing.split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        _, kind, oid, size = metadata.split()
        if kind == b"blob" and size == b"BAD":
            unavailable[os.fsdecode(name)] = oid.decode("ascii")
    return unavailable


def checkout_tree_inventory(repo: Path, commit: str, env: dict[str, str]) -> tuple[list[str], list[str]]:
    """Read this commit's directory IDs, including the first missing ID on each reachable path."""
    listing = subprocess.check_output(
        ["git", "rev-list", "--no-walk", "--objects", "--no-object-names", "--filter=blob:none",
         "--missing=print", commit, "--"], cwd=repo, env=env, stderr=subprocess.PIPE, timeout=120,
    )
    rows = listing.decode("ascii").splitlines()
    return ([row for row in rows if not row.startswith("?") and row != commit],
            sorted(row[1:] for row in rows if row.startswith("?")))


def checkout_gaps(repo: Path, commit: str, env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    offline = {**(os.environ if env is None else env), "GIT_NO_LAZY_FETCH": "1",
               "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": ""}
    try:
        return [], unavailable_checkout_blobs(repo, commit, env=offline)
    except subprocess.CalledProcessError:
        _, missing = checkout_tree_inventory(repo, commit, offline)
        if not missing:
            raise
        return missing, {}  # Missing directories must be restored before enumerating their files.


def authorize_mission_worktree(
    repo_path: Path, target_ref: str = "HEAD", *, command_runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Price the requested commit against shared storage after eligible reclamation."""
    from blackhole_agent.revision_checkout import checkout_payload_bytes
    from blackhole_agent.unbound import git_text

    repo = Path(repo_path)
    cap = int(CAP_BYTES)
    preventive = min(int(PREVENTIVE_BYTES), cap)
    policy = BudgetPolicy(cap_bytes=cap, preventive_bytes=preventive)
    roots = RepositoryStorage(repo)
    target_head = git_text(repo, ["git", "rev-parse", "--verify", "--end-of-options", f"{target_ref}^{{commit}}"],
                           command_runner=command_runner)
    pricing_details: dict[str, Any] = {"checkout_commit": target_head}
    try:
        try:
            price = checkout_payload_bytes(repo, target_head)
        except subprocess.TimeoutExpired:
            # Restart from a clean scratch index, on the same pinned revision.
            pricing_details["pricing_retried"] = True
            price = checkout_payload_bytes(repo, target_head, timeout=120)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = getattr(error, "stderr", None)
        pricing_details["pricing_error"] = (detail.decode(errors="replace").strip() if detail else str(error))[-500:]
        if isinstance(error, subprocess.CalledProcessError) and {"read-tree", "ls-files"}.intersection(error.cmd):
            try:
                trees, unavailable = checkout_gaps(repo, target_head)
            except (OSError, subprocess.SubprocessError):
                trees, unavailable = [], {}  # Keep the original pricing diagnostic.
            if trees:
                pricing_details["unavailable_trees"] = trees
                pricing_details["pricing_error"] = f"Unavailable Git checkout trees: {', '.join(trees[:3])}"
            elif unavailable:
                pricing_details["unavailable_blobs"] = unavailable
                pricing_details["pricing_error"] = (
                    f"Unavailable Git blobs for {len(unavailable)} checkout path(s), including {next(iter(unavailable))!r}"
                )
            if trees or unavailable:
                command = "repair-checkout" if trees else "repair-checkout-blobs"
                pricing_details["repair_command"] = [
                    "blackhole-unbound", command, target_head, "--repo-path", str(repo.resolve()),
                ]
        price = None
    before = measure_roots(roots)
    after = before
    temp_reclaim: dict[str, Any] = {}
    reclaim_report: dict[str, Any] | None = None
    supervisor_report: dict[str, Any] | None = None
    if price is not None and before["complete"]:
        temp_reclaim = reclaim_process_attributable_temps(active_paths=[repo])
        reclaim_report = reclaim_completed_for_budget(repo)
        supervisor_report = reclaim_supervisor_evolution_checkouts(repo, record_receipt=False)
        after = measure_roots(roots)
    receipt = govern_expansion(roots, additional_bytes=price, policy=policy, already_measured=after)
    expansion = receipt["expansion"]
    expansion.update(pricing_details)
    if reclaim_report is not None:
        compact = _compact_worktree_reclaim(reclaim_report)
        receipt["bytes_before"] = int(before["logical_bytes"])
        receipt["file_count_before"] = int(before["file_count"])
        receipt["measurement_before"] = _compact_measurement(before)
        receipt["worktree_reclaim"] = compact
        targets = list(receipt.get("cleanup_targets") or [])
        targets.extend(_checkout_cleanup_targets(compact))
        receipt["cleanup_targets"] = targets
    if supervisor_report is not None:
        _merge_supervisor_reclaim(receipt, supervisor_report)
    receipt["temp_reclaim"] = {
        "removed": list(temp_reclaim.get("removed") or []),
        "skipped": list(temp_reclaim.get("skipped") or [])[:20],
    }
    _write_receipt(repo / ".blackhole-agent" / "unbound" / "storage-budget.json", receipt)
    if expansion.get("allowed") is not True:
        raise StorageBudgetRefusal(str(expansion.get("reason") or "refused"), receipt)
    return receipt


def _needs_housekeeping(measurement: dict[str, Any], additional_bytes: int, policy: BudgetPolicy) -> bool:
    logical = int(measurement["logical_bytes"])
    return logical >= policy.preventive_bytes or logical + additional_bytes > policy.cap_bytes or logical >= policy.cap_bytes


def _authorize(measurement: dict[str, Any], additional_bytes: int | None, policy: BudgetPolicy) -> tuple[bool, str, bool]:
    logical = int(measurement["logical_bytes"])
    complete = bool(measurement["complete"])
    cap_satisfied = complete and logical <= policy.cap_bytes
    if not complete:
        return False, "measurement_incomplete", False
    if logical >= policy.cap_bytes:
        return False, "at_cap", cap_satisfied
    if additional_bytes is None:
        return False, "checkout_size_unknown", cap_satisfied
    if logical + additional_bytes > policy.cap_bytes:
        return False, "would_cross_cap", cap_satisfied
    return True, "within_cap", cap_satisfied


def _compact_measurement(measurement: dict[str, Any]) -> dict[str, Any]:
    ranked = sorted(measurement["roots"], key=lambda item: int(item["logical_bytes"]), reverse=True)
    detailed = {item["root"] for item in ranked[:12]}
    return {
        "size_kind": measurement["size_kind"],
        "logical_bytes": measurement["logical_bytes"],
        "file_count": measurement["file_count"],
        "complete": measurement["complete"],
        "unmeasured_owned_count": measurement["unmeasured_owned_count"],
        "unmeasured_owned": measurement["unmeasured_owned"],
        "reparse_not_followed_count": measurement["reparse_not_followed_count"],
        "reparse_not_followed": measurement["reparse_not_followed"],
        "nested_roots": measurement["nested_roots"],
        "roots": [
            {
                "root": item["root"],
                "logical_bytes": item["logical_bytes"],
                "file_count": item["file_count"],
                "reparse_count": item["reparse_count"],
                "unmeasured_count": item["unmeasured_count"],
                "top_children": item["top_children"] if item["root"] in detailed else [],
            }
            for item in measurement["roots"]
        ],
    }


def _entry_stats(
    directory: str, issues: list[dict[str, Any]], *, fresh: bool = False,
) -> Iterator[tuple[os.DirEntry, os.stat_result]]:
    # Windows can return a cached length for an open writer even in a new directory listing.
    windows = os.name == "nt"
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if windows and fresh:
                        info = os.lstat(entry.path)
                    else:
                        info = entry.stat(follow_symlinks=False)
                        # A newly initialized lock can keep its cached length at zero until released.
                        if windows and info.st_size == 0 and stat.S_ISREG(info.st_mode):
                            info = os.lstat(entry.path)
                except OSError as exc:
                    issues.append({"path": entry.path, "reason": str(exc)})
                else:
                    yield entry, info
    except OSError as exc:
        issues.append({"path": directory, "reason": str(exc)})


_EntryStamp = int | tuple[int, ...]
_PathSnapshot = tuple[tuple[int, ...], dict[str, _EntryStamp] | None]
_DIRECTORY_ENTRY = (stat.S_IFDIR,)


def _measure_stable(roots: Sequence[Path]) -> list[dict[str, Any]]:
    """Verify names and logical sizes across the scan, retrying changed roots once."""
    scans = {root: _measure_one(root) for root in roots}
    for attempt in range(2):
        # Even an earlier root can change while a later root is being walked.
        drift = {root: issues for root, (_, paths) in scans.items() if (issues := _storage_drift(paths))}
        if not drift or attempt:
            break
        scans.update((root, _measure_one(root, fresh=True)) for root in drift)
    for root, issues in drift.items():
        report = scans[root][0]
        report["unmeasured_owned"].extend(issues)
        report.update(logical_bytes=0, file_count=0, directory_count=0, top_children=[],
                      reparse_count=0, reparse_not_followed=[],
                      unmeasured_count=len(report["unmeasured_owned"]))
    return [report for report, _ in scans.values()]


def _measure_one(root: Path, *, fresh: bool = False) -> tuple[dict[str, Any], dict[str, _PathSnapshot]]:
    root_abs = os.path.abspath(root)
    unmeasured: list[dict[str, Any]] = []
    reparses: list[dict[str, Any]] = []
    children: dict[str, tuple[int, int]] = {}
    paths: dict[str, _PathSnapshot] = {}

    def record(path: str, entry: _EntryStamp, child: str) -> None:
        if isinstance(entry, int):
            size, count = children.get(child, (0, 0))
            children[child] = (size + entry, count + 1)
        elif entry[0] == stat.S_IFLNK:
            row = _reparse_record(path, root_abs)
            reparses.append(row)
            if not child or row["counts_as_unmeasured_owned"]:
                reason = row["unmeasured_reason"] if child else "root is a reparse point and was not followed"
                unmeasured.append({"path": path, "reason": reason})
        else:
            unmeasured.append({"path": path, "reason": "not a regular file"})

    stack = [(root_abs, "")]
    while stack:
        path, branch = stack.pop()
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            unmeasured.append({"path": path, "reason": "directory disappeared during scan" if branch else "root missing"})
            continue
        except OSError as exc:
            unmeasured.append({"path": path, "reason": str(exc)})
            continue
        entry_stamp = _entry_stamp(info)
        stamp = _storage_stamp(info, entry_stamp)
        if entry_stamp != _DIRECTORY_ENTRY:
            if not branch:
                paths[path] = (stamp, None)
            record(path, entry_stamp, branch)
            continue
        entries: dict[str, _EntryStamp] = {}
        paths[path] = (stamp, entries)
        pending = []
        for entry, info in _entry_stats(path, unmeasured, fresh=fresh):
            entry_stamp = entries[entry.name] = _entry_stamp(info)
            child = branch or entry.name
            if entry_stamp == _DIRECTORY_ENTRY:
                pending.append((entry.path, child))
            else:
                record(entry.path, entry_stamp, child)
        stack.extend(reversed(pending))
    root_counts = children.pop("", (0, 0))
    return {
        "root": root_abs,
        "logical_bytes": root_counts[0] + sum(size for size, _ in children.values()),
        "file_count": root_counts[1] + sum(count for _, count in children.values()),
        "directory_count": len(paths) - 1 if paths else 0,
        "reparse_count": len(reparses),
        "unmeasured_count": len(unmeasured),
        "unmeasured_owned": unmeasured,
        "reparse_not_followed": reparses,
        "top_children": [
            {"name": name, "logical_bytes": size, "files": count}
            for name, (size, count) in sorted(children.items(), key=lambda item: item[1][0], reverse=True)[:15]
        ],
    }, paths


def _storage_drift(paths: dict[str, _PathSnapshot]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for path, (stamp, entries) in paths.items():
        try:
            info = os.lstat(path)
            if stamp == _storage_stamp(info, _entry_stamp(info)):
                if entries is None:
                    continue
                previous_errors = len(issues)
                current = {entry.name: _entry_stamp(info) for entry, info in _entry_stats(path, issues, fresh=True)}
                if entries == current and len(issues) == previous_errors:
                    continue
            reason = "storage entries or file lengths changed during rescan"
        except OSError as exc:
            reason = str(exc)
        issues.append({"path": path, "reason": reason})
    return issues


def _storage_stamp(info: os.stat_result, entry: _EntryStamp) -> tuple[int, ...]:
    # A same-size write cannot change the budget. Directory times still help detect renames.
    identity = (info.st_dev, info.st_ino, info.st_mode)
    return (*identity, entry) if isinstance(entry, int) else (*identity, *entry, info.st_mtime_ns, info.st_ctime_ns)


def _entry_stamp(info: os.stat_result) -> _EntryStamp:
    if _reparse_stat(info):
        return stat.S_IFLNK, info.st_size, info.st_mtime_ns
    mode = stat.S_IFMT(info.st_mode)
    return info.st_size if mode == stat.S_IFREG else (mode,)


def _reparse_record(path: str, root_abs: str) -> dict[str, Any]:
    target_raw = None
    try:
        target_raw = os.readlink(path)
    except OSError:
        target_raw = None
    target = _link_target(path, target_raw) if target_raw else None
    record: dict[str, Any] = {
        "path": os.path.abspath(path),
        "target": target,
        "followed": False,
        "target_bytes_counted": False,
    }
    if target is None:
        record["counts_as_unmeasured_owned"] = True
        record["unmeasured_reason"] = "reparse target could not be read"
        return record
    if not _inside(root_abs, target):
        record["target_outside_root"] = True
        record["counts_as_unmeasured_owned"] = False
        record["note"] = "outside target was not followed and is not counted as zero bytes"
        return record
    reachable = not _is_reparse(target) and not _reparse_between(root_abs, target)
    record["target_inside_root"] = True
    record["target_reachable_without_link"] = reachable
    if reachable:
        record["counts_as_unmeasured_owned"] = False
        record["note"] = "target path is inside the root and is counted on its own directory entry"
    else:
        record["counts_as_unmeasured_owned"] = True
        record["unmeasured_reason"] = "internal reparse target was not followed"
    return record


def _maintain(
    measurement: dict[str, Any],
    *,
    closed_logs: Sequence[Path | str],
    scratch_dirs: Sequence[Path | str],
    active_paths: Sequence[Path | str],
    tail_bytes: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    roots = [str(item["root"]) for item in measurement["roots"]]
    active = [os.path.abspath(path) for path in active_paths]
    actions: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for raw in closed_logs:
        outcome = _rotate_log(Path(raw), roots, active, tail_bytes)
        (actions if outcome["outcome"] == "rotated" else skipped).append(outcome)
    for raw in scratch_dirs:
        deleted, left = _reclaim_scratch(Path(raw), roots, active)
        actions.extend(deleted)
        skipped.extend(left)
    return actions, skipped


def _rotate_log(path: Path, roots: Sequence[str], active: Sequence[str], tail_bytes: int) -> dict[str, Any]:
    absolute = os.path.abspath(path)
    refusal = _refuse_mutation(absolute, roots, active, kind="log")
    if refusal:
        return {"path": absolute, "action": "rotate_log_tail", "outcome": "skipped", "reason": refusal}
    if not _is_log_name(absolute):
        return {
            "path": absolute,
            "action": "rotate_log_tail",
            "outcome": "skipped",
            "reason": "not a stdout or stderr log",
        }
    try:
        size = os.path.getsize(absolute)
    except OSError as exc:
        return {"path": absolute, "action": "rotate_log_tail", "outcome": "skipped", "reason": str(exc)}
    if size <= tail_bytes:
        return {
            "path": absolute,
            "action": "rotate_log_tail",
            "outcome": "skipped",
            "reason": "already within diagnostic tail",
        }
    try:
        with open(absolute, "rb") as handle:
            handle.seek(max(0, size - tail_bytes))
            data = handle.read()
    except OSError as exc:
        return {"path": absolute, "action": "rotate_log_tail", "outcome": "skipped", "reason": str(exc)}
    newline = data.find(b"\n")
    if 0 < newline < min(256, len(data) - 1):
        data = data[newline + 1 :]
    temporary = absolute + ".tail-tmp"
    if _refuse_mutation(temporary, roots, active, kind="log"):
        return {
            "path": absolute,
            "action": "rotate_log_tail",
            "outcome": "skipped",
            "reason": "tail temporary path is outside the measured root",
        }
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, absolute)
    except OSError as exc:
        try:
            if os.path.lexists(temporary):
                os.remove(temporary)
        except OSError:
            pass
        return {"path": absolute, "action": "rotate_log_tail", "outcome": "skipped", "reason": str(exc)}
    try:
        after = os.path.getsize(absolute)
    except OSError:
        after = len(data)
    return {
        "path": absolute,
        "action": "rotate_log_tail",
        "outcome": "rotated",
        "bytes_before": size,
        "bytes_after": after,
        "reason": "closed stdout/stderr log replaced with its diagnostic tail",
    }


def _skipped_scratch(path: str, reason: str) -> dict[str, str]:
    return {"path": path, "action": "delete_scratch", "outcome": "skipped", "reason": reason}


def _reclaim_scratch(
    scratch: Path, roots: Sequence[str], active: Sequence[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    absolute = os.path.abspath(scratch)
    deleted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    container = _owning_root(absolute, roots)
    if container is None or not _strictly_inside(container, absolute):
        skipped.append(_skipped_scratch(absolute, "scratch directory must stay strictly inside a measured root"))
        return deleted, skipped
    if _is_reparse(absolute) or _reparse_between(container, absolute) or _protected(absolute):
        skipped.append(_skipped_scratch(absolute, "scratch directory is protected or a reparse point"))
        return deleted, skipped
    candidates: list[str] = []
    repro_dirs: list[str] = []
    stack = [absolute]
    while stack:
        current = stack.pop()
        if _is_reparse(current):
            skipped.append(_skipped_scratch(current, "reparse point was not followed or deleted"))
            continue
        try:
            iterator = os.scandir(current)
        except OSError as exc:
            skipped.append(_skipped_scratch(current, str(exc)))
            continue
        with iterator:
            for entry in iterator:
                if _is_reparse(entry.path):
                    skipped.append(_skipped_scratch(os.path.abspath(entry.path), "reparse point was not followed or deleted"))
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    skipped.append(_skipped_scratch(entry.path, str(exc)))
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if Path(entry.path).name in _REPRO_DIRS:
                        repro_dirs.append(entry.path)
                    stack.append(entry.path)
                    continue
                if stat.S_ISREG(st.st_mode) and _reproducible(absolute, entry.path):
                    candidates.append(entry.path)
    for candidate in candidates:
        result = _unlink_reproducible(candidate, container, absolute, active)
        if result["outcome"] == "deleted":
            deleted.append(result)
        else:
            skipped.append(result)
    _remove_empty_repro_dirs(repro_dirs, container, absolute, active, skipped)
    return deleted, skipped


def _unlink_reproducible(path: str, root: str, scratch: str, active: Sequence[str]) -> dict[str, Any]:
    absolute = os.path.abspath(path)
    refusal = _refuse_mutation(absolute, [root], active, kind="scratch")
    if refusal:
        return _skipped_scratch(absolute, refusal)
    if not _strictly_inside(scratch, absolute) or not _reproducible(scratch, absolute):
        return _skipped_scratch(absolute, "path is not reproducible scratch inside the declared directory")
    if _is_reparse(absolute) or not os.path.isfile(absolute):
        return _skipped_scratch(absolute, "path changed before deletion")
    try:
        size = os.path.getsize(absolute)
        os.remove(absolute)
    except OSError as exc:
        return _skipped_scratch(absolute, str(exc))
    return {
        "path": absolute,
        "action": "delete_scratch",
        "outcome": "deleted",
        "bytes_before": size,
        "bytes_after": 0,
        "reason": "reproducible scratch file removed",
    }


def _remove_empty_repro_dirs(
    repro_dirs: Sequence[str],
    root: str,
    scratch: str,
    active: Sequence[str],
    skipped: list[dict[str, Any]],
) -> None:
    for current in sorted(repro_dirs, key=lambda item: len(item), reverse=True):
        absolute = os.path.abspath(current)
        if _is_reparse(absolute) or _refuse_mutation(absolute, [root], active, kind="scratch"):
            continue
        if not _strictly_inside(scratch, absolute) or Path(absolute).name not in _REPRO_DIRS:
            continue
        try:
            os.rmdir(absolute)
        except OSError as exc:
            skipped.append(_skipped_scratch(absolute, str(exc)))


def _refuse_mutation(path: str, roots: Iterable[str], active: Sequence[str], *, kind: str) -> str:
    absolute = os.path.abspath(path)
    if _is_reparse(absolute):
        return "reparse point is not modified"
    root = _owning_root(absolute, roots)
    if root is None:
        return "path is outside every measured root"
    if _reparse_between(root, absolute):
        return "path traverses a reparse point"
    if kind == "scratch" and not _strictly_inside(root, absolute):
        return "refusing to modify a measured root itself"
    if _protected(absolute):
        return "protected git, environment, or credential path"
    if _is_active(absolute, active):
        return "path is in the active set"
    return ""


def _write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    absolute = os.path.abspath(path)
    parent = os.path.dirname(absolute)
    os.makedirs(parent, exist_ok=True)
    temporary = absolute + ".tmp"
    payload = json.dumps(receipt, indent=2, sort_keys=True).encode("utf-8")
    with open(temporary, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, absolute)


def _is_log_name(path: str) -> bool:
    name = Path(path).name.lower()
    return name.endswith(".stdout.log") or name.endswith(".stderr.log") or name.endswith(
        ".stdout"
    ) or name.endswith(".stderr")


def _reproducible(scratch: str, path: str) -> bool:
    relative = os.path.relpath(os.path.abspath(path), os.path.abspath(scratch))
    parts = Path(relative).parts
    if any(part in _REPRO_DIRS for part in parts[:-1]):
        return True
    return Path(path).suffix.lower() in _REPRO_SUFFIXES


def _protected(path: str) -> bool:
    parts = {part.casefold() for part in Path(path).parts}
    if parts & _PROTECTED_PARTS:
        return True
    name = Path(path).name.casefold()
    if name in _PROTECTED_NAMES:
        return True
    return name.endswith(".pem") or name.endswith(".key")


def _is_active(path: str, active: Sequence[str]) -> bool:
    absolute = _norm(path)
    for item in active:
        item_abs = _norm(item)
        if absolute == item_abs or _inside(item, path):
            return True
    return False


def _owning_root(path: str, roots: Iterable[str]) -> str | None:
    matches = [root for root in roots if _inside(root, path)]
    if not matches:
        return None
    return max(matches, key=lambda item: len(_norm(item)))


def _inside(parent: Path | str, child: Path | str) -> bool:
    parent_norm = _norm(parent)
    child_norm = _norm(child)
    try:
        common = _norm(os.path.commonpath([parent_norm, child_norm]))
    except ValueError:
        return False
    return common == parent_norm


def _strictly_inside(parent: Path | str, child: Path | str) -> bool:
    return _inside(parent, child) and _norm(parent) != _norm(child)


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _reparse_stat(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE) or stat.S_ISLNK(info.st_mode)


def _is_reparse(path: str) -> bool:
    try:
        return _reparse_stat(os.lstat(path))
    except OSError:
        return False


def _reparse_between(root: str, path: str) -> bool:
    root_norm = _norm(root)
    current = os.path.abspath(path)
    while True:
        if _norm(current) == root_norm:
            return False
        if _is_reparse(current):
            return True
        parent = os.path.dirname(current)
        if _norm(parent) == _norm(current):
            return True
        current = parent


def _link_target(path: str, raw: str) -> str:
    value = raw
    for prefix in ("\\\\?\\", "\\??\\"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    if os.path.isabs(value):
        return os.path.abspath(value)
    return os.path.abspath(os.path.join(os.path.dirname(path), value))
