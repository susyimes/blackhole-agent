"""Exercise byte accounting, bounded reclamation, and junction handling."""

import json
import os
import subprocess
import tempfile
from pathlib import Path


def _write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _under(budget, root: Path) -> dict:
    policy = budget.BudgetPolicy(cap_bytes=10_000, preventive_bytes=5_000, log_tail_bytes=32)
    closed, scratch, keep = (root / name for name in ("closed.stdout.log", "scratch", "keep.txt"))
    files = {closed: b"A" * 280 + b"TAILMARKER", scratch / "pkg/__pycache__/mod.pyc": b"pyc-bytes", keep: b"keep"}
    for path, payload in files.items():
        _write(path, payload)
    receipt = budget.govern_expansion([root], additional_bytes=10, policy=policy,
                                      closed_logs=[closed], scratch_dirs=[scratch])
    expansion = receipt["expansion"]
    return {
        "allowed": expansion["allowed"] is True,
        "reason_within_cap": expansion["reason"] == "within_cap",
        "cap_satisfied": expansion["cap_satisfied"] is True,
        "intact": all(path.read_bytes() == payload for path, payload in files.items()),
        "no_cleanup": receipt["cleanup_targets"] == [],
    }


def _preventive(budget, root: Path) -> dict:
    policy = budget.BudgetPolicy(cap_bytes=20_000, preventive_bytes=500, log_tail_bytes=32)
    closed, active, scratch = (root / name for name in ("closed.stdout.log", "active.stdout.log", "scratch"))
    pyc = scratch / "pkg/__pycache__/mod.pyc"
    preserved = {
        "active_unchanged": (active, b"ACTIVE-MISSION-LOG" * 40),
        "credential_unchanged": (root / "credentials.json", b'{"token":"keep"}'),
        "nested_secret_unchanged": (scratch / ".pytest_cache/credentials.json", b'{"nested":"keep"}'),
        "source_unchanged": (root / "source.py", b"print('source')\n"),
        "keep_unchanged": (scratch / "keep.txt", b"keep-me"),
    }
    for path, payload in [(closed, b"A" * 900 + b"TAILMARKER"), (pyc, b"reproducible-bytecode"), *preserved.values()]:
        _write(path, payload)
    receipt_path = root / "receipt.json"
    receipt = budget.govern_expansion([root], additional_bytes=10, policy=policy, closed_logs=[closed, active],
                                      scratch_dirs=[scratch], active_paths=[active], receipt_path=receipt_path)
    stored = json.loads(receipt_path.read_bytes())
    cleanup = {item["path"]: item["outcome"] for item in receipt["cleanup_targets"]}
    closed_now = closed.read_bytes()
    return {
        "allowed": receipt["expansion"]["allowed"] is True,
        "closed_tail": closed_now.endswith(b"TAILMARKER") and len(closed_now) <= 32,
        **{name: path.read_bytes() == payload for name, (path, payload) in preserved.items()},
        "pyc_removed": not pyc.exists(),
        "rotated_path": cleanup.get(str(closed)) == "rotated",
        "deleted_path": cleanup.get(str(pyc)) == "deleted",
        "active_skipped": any(item["path"] == str(active) and item["outcome"] == "skipped" for item in receipt["skipped"]),
        "receipt_lists_targets": any(item["path"] == str(closed) for item in stored["cleanup_targets"]),
    }


def _at_cap(budget, root: Path) -> dict:
    policy = budget.BudgetPolicy(cap_bytes=4096, preventive_bytes=2048, log_tail_bytes=32)
    source, payload = root / "source.py", b"S" * 4096
    _write(source, payload)
    receipt = budget.govern_expansion([root], additional_bytes=1, policy=policy)
    expansion = receipt["expansion"]
    return {
        "refused": expansion["allowed"] is False,
        "reason_at_cap": expansion["reason"] == "at_cap",
        "source_unchanged": source.read_bytes() == payload,
        "cap_satisfied": expansion["cap_satisfied"] is True,
        "no_cleanup": receipt["cleanup_targets"] == [],
    }


def _junction(budget, parent: Path) -> dict:
    root, outside = parent / "root", parent / "outside"
    outside_file, link = outside / "big.bin", root / "jump"
    _write(root / "inside.bin", b"I" * 123)
    _write(outside_file, b"O" * 50_000)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True, check=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    measured = budget.measure_roots([root])
    listed = measured["reparse_not_followed"]
    return {
        "created": bool(listed) and listed[0]["path"] == str(link),
        "logical_bytes": measured["logical_bytes"] == 123,
        "outside_unchanged": outside_file.stat().st_size == 50_000,
        "listed": bool(listed),
        "not_followed": all(item["followed"] is False for item in listed),
        "target_not_counted": all(item["target_bytes_counted"] is False for item in listed),
        "complete": measured["complete"] is True,
    }


def _missing(budget, root: Path) -> dict:
    receipt = budget.govern_expansion([root], additional_bytes=1)
    expansion = receipt["expansion"]
    return {
        "refused": expansion["allowed"] is False,
        "reason": expansion["reason"] == "measurement_incomplete",
        "cap_not_satisfied": expansion["cap_satisfied"] is False,
        "listed": any(item["reason"] == "root missing" for item in receipt["measurement_after"]["unmeasured_owned"]),
    }


def main() -> None:
    observed = {}
    try:
        from blackhole_agent import storage_budget as budget

        with tempfile.TemporaryDirectory(prefix="budget-governor-") as folder:
            root = Path(folder).resolve()
            observed = {
                "cap_bytes": budget.CAP_BYTES == 32_212_254_720,
                "preventive_bytes": budget.PREVENTIVE_BYTES == 25_769_803_776,
            }
            for case in (_under, _preventive, _at_cap, _junction, _missing):
                name = case.__name__.lstrip("_")
                observed[name] = case(budget, root / name)
        passed = all(all(value.values()) if isinstance(value, dict) else value for value in observed.values())
    except Exception as exc:
        passed = False
        observed["error"] = f"{type(exc).__name__}: {exc}"
    print(json.dumps({"passed": passed, "observed": observed}))


if __name__ == "__main__":
    main()
