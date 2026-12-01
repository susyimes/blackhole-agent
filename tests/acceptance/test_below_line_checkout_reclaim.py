# replay-input: tests/acceptance/test_budget_reclaims_published_worktrees.py
"""Exercise admission when publication-time reclamation is disabled.

Below the preventive line only the older clean published checkout is removed.
An incomplete measurement retains every checkout, including unique files.
"""

from __future__ import annotations

import json
import runpy
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import storage_budget as budget

PROBES = Path(budget.__file__).resolve().parents[2] / "tests/acceptance"
FIXTURE = runpy.run_path(str(PROBES / "test_budget_reclaims_published_worktrees.py"))


def _build(root: Path) -> dict[str, Path]:
    repo = FIXTURE["_init_repo"](root)
    paths = {"repo": repo}
    for day, name in enumerate(("older", "newer", "dirty", "active", "local-only"), start=1):
        checkout = FIXTURE["_make_mission"](repo, name, f"2026-01-{day:02}T00:00:00Z",
                                            status="active" if name == "active" else "complete")
        paths[name.replace("-", "_")] = checkout
        if name != "local-only":
            FIXTURE["_git"](repo, "push", "origin", "HEAD:main")
        if name == "dirty":
            (checkout / "stray.txt").write_text("unique leftover\n", encoding="utf-8")
    return paths


def _observe(paths: dict[str, Path], *, incomplete: bool = False) -> dict:
    receipt = FIXTURE["_authorize"](paths["repo"], cap_bytes=10**15, preventive_bytes=10**15)
    result = FIXTURE["_observe"](paths, receipt)
    result.pop("growth_bytes")
    result.update({key: receipt.get(key) for key in ("refused", "bytes_before", "preventive_bytes")})
    if incomplete:
        expansion = receipt.get("expansion") or {}
        result["measurement_incomplete"] = "measurement_incomplete" in (result["refused"], expansion.get("reason"))
    return result


def _below_line(root: Path) -> dict:
    observed = _observe(_build(root))
    before, line = observed["bytes_before"], observed["preventive_bytes"]
    observed["below_line"] = isinstance(before, int) and isinstance(line, int) and before < line
    return observed


def _incomplete(root: Path) -> dict:
    paths = _build(root)
    measure = budget.measure_roots

    def incomplete(roots):
        return {**measure(roots), "complete": False, "unmeasured_owned_count": 1,
                "unmeasured_owned": [{"path": "synthetic", "reason": "probe"}]}

    with patch.object(budget, "measure_roots", incomplete):
        return _observe(paths, incomplete=True)


def _passed(below: dict[str, object], incomplete: dict[str, object]) -> bool:
    kept = ("newer_exists", "dirty_exists", "active_exists", "local_only_exists")
    for case in (below, incomplete):
        if any(case.get(key) is not True for key in kept):
            return False
        if case.get("stray_text") != "unique leftover\n" or case.get("forced_remove") is not False:
            return False
    return (
        below.get("below_line") is True
        and below.get("allowed") is True
        and below.get("older_exists") is False
        and below.get("stray_exists") is True
        and below.get("reclaimed_ids") == ["older"]
        and below.get("ancestor_refs") == ["origin/main"]
        and incomplete.get("older_exists") is True
        and incomplete.get("reclaimed_ids") == []
        and incomplete.get("measurement_incomplete") is True
    )


def main() -> dict:
    observed = {"family": "below-line-checkout-reclaim"}
    try:
        with tempfile.TemporaryDirectory(prefix="ba-below-line-wt-") as scratch:
            below = _below_line(Path(scratch) / "below")
            incomplete = _incomplete(Path(scratch) / "incomplete")
        observed.update(below_line=below, incomplete=incomplete)
        return {"passed": _passed(below, incomplete), "observed": observed}
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        return {"passed": False, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
