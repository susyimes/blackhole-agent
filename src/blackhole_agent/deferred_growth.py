"""Keep work refused before a growth mutation started, independently of the feed cursor."""

from __future__ import annotations

import json
import os
import re
import subprocess
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from blackhole_agent.file_guard import atomic_write_json, file_guard, try_file_guard
from blackhole_agent.growth_billing import BILLING_DIRECTORY, GrowthProviderDeferred
from blackhole_agent.proposal_synthesis import stable_hash
from blackhole_agent.self_model import SelfModelSnapshot

if TYPE_CHECKING:
    from blackhole_agent.github_growth import SelfEvolutionPlan, SelfEvolutionRunResult


@dataclass(frozen=True)
class DeferredPlan:
    path: Path
    request: dict[str, Any]

    def record(self, status: str, **details: str) -> None:
        atomic_write_json(self.path, {"request": self.request, "status": status, **details}, ensure_ascii=True)


def claim_growth_checkout(git_directory: Path) -> ExitStack:
    # Each linked worktree has its own Git directory. Other checkouts can progress independently.
    lease = try_file_guard(git_directory / "blackhole-growth-mutation")
    if lease is None:
        raise GrowthProviderDeferred("Growth deferred while another mutation owns this checkout")
    return lease


def _path(output: Path, identifier: str) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", identifier):
        raise ValueError("Expected the deferred plan ID printed by growth")
    return output / BILLING_DIRECTORY / "plans" / (identifier + ".json")


def clean_plan_base(checkout: Path) -> dict[str, str] | None:
    """Identify the revision and repository-relative working directory used for planning."""
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=checkout,
                                       stderr=subprocess.PIPE, timeout=30)

    try:
        if git("status", "--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=none"):
            return None
        head, prefix = git("rev-parse", "HEAD", "--show-prefix").removesuffix(b"\n").split(b"\n", 1)
        return {"base_head": head.decode("ascii"), "git_prefix": os.fsdecode(prefix)}
    except (OSError, subprocess.SubprocessError):
        return None


def save_deferred_plan(output: Path, plan: SelfEvolutionPlan, route: dict, base: dict[str, str] | None) -> str:
    if not base or clean_plan_base(Path(plan.repo_path)) != base:
        raise ValueError("The planned checkout was dirty, unavailable or changed revision")
    request = {"plan": asdict(plan), "route": route, **base}
    identifier = stable_hash(request)
    path = _path(output, identifier)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_guard(path):
        if not path.exists():
            DeferredPlan(path, request).record("pending")
    return identifier


def resume_deferred_plan(output: Path, identifier: str, checkout: Path, route: dict,
                         dispatch: Callable[..., SelfEvolutionRunResult]) -> Path:
    from blackhole_agent.github_growth import SelfEvolutionPlan

    path = _path(output, identifier)
    if not path.is_file():
        raise ValueError(f"Unknown deferred plan {identifier}")
    lease = try_file_guard(path)
    if lease is None:
        raise GrowthProviderDeferred(f"Another process is resuming deferred plan {identifier}")
    with lease:
        record = json.loads(path.read_bytes())
        request = record["request"]
        if stable_hash(request) != identifier:
            raise ValueError("Deferred plan contents differ from the saved ID")
        if request["route"] != route:
            raise ValueError(f"Resume requires the original provider route and execution controls: {request['route']}")
        if record["status"] == "completed":
            return Path(record["result_path"])
        if record["status"] != "pending":
            raise ValueError(f"Plan already dispatched in {record['checkout']}. Inspect run {record['result_path']}")
        if clean_plan_base(checkout) != {key: request[key] for key in ("base_head", "git_prefix")}:
            raise ValueError(f"Deferred plan requires a clean checkout at {request['base_head']} in {request['git_prefix'] or '.'}")
        values = dict(request["plan"], repo_path=str(checkout.resolve()))
        values["self_model_before"] = SelfModelSnapshot(**values["self_model_before"])
        ticket = DeferredPlan(path, request)
        result = dispatch(SelfEvolutionPlan(**values), deferred=ticket)
        receipt = result.result_path.resolve()
        ticket.record("completed", result_path=str(receipt))
        return receipt
