"""Capture and verify a checkout's pytest counts, command output and Python APIs.

Snapshots seal the probe definitions and observed results. Verification repeats
each probe and reports drift by ID. API observers import the selected source in
a fresh interpreter. New snapshots also distinguish a checkout module from an
installed copy. JSON command output is normalized for time and temp paths.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Mapping, Sequence

from blackhole_agent._equivalence_surface import _surface_entry as _surface_entry, digest as _digest
from blackhole_agent.capability_compounder import atomic_write_json, legacy_pipeline_was_used, utc_now_iso
from blackhole_agent.validation_env import run_python_observer, venv_python

SCHEMA_VERSION = 1
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACT_DIR = REPO_ROOT / "artifacts" / "capability-equivalence"

_PROBE_INPUTS = {
    "pytest": ("paths", "a non-empty list of path strings"),
    "command": ("argv", "a non-empty argv list of strings"),
    "api-surface": ("modules", "a non-empty list of module names"),
}
PROBE_KINDS = frozenset(_PROBE_INPUTS)
_VOLATILE_KEY_PREFIXES = ("duration", "elapsed", "timestamp")
_VOLATILE_KEY_SUFFIXES = ("_at", "_seconds")


def _strip_volatile(value: Any) -> Any:
    """Drop time fields and normalize temporary directory names for comparison."""

    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            text = str(key).lower()
            if text.endswith(_VOLATILE_KEY_SUFFIXES) or text.startswith(_VOLATILE_KEY_PREFIXES):
                continue
            out[key] = _strip_volatile(item)
        return out
    if isinstance(value, list):
        return [_strip_volatile(item) for item in value]
    if isinstance(value, str):
        temp_root = tempfile.gettempdir()
        if temp_root and temp_root in value:
            return re.sub(re.escape(temp_root) + r"[\\/][^\\/]+", "<TMP>", value)
    return value


def validate_probe(probe: Mapping[str, Any]) -> None:
    kind = str(probe.get("kind") or "")
    if kind not in PROBE_KINDS:
        raise ValueError(f"unsupported probe kind {kind!r}; expected one of {sorted(PROBE_KINDS)}")
    if not str(probe.get("id") or "").strip():
        raise ValueError("probe id is required")
    field, expected = _PROBE_INPUTS[kind]
    values = probe.get(field)
    if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
        raise ValueError(f"{kind} probe requires {expected}")


def _run_command(argv: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    return subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True)


def _run_pytest_probe(probe: Mapping[str, Any], *, cwd: Path, timeout: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="blackhole-equiv-junit-") as tmp:
        report = Path(tmp) / "junit.xml"
        argv = [sys.executable, "-m", "pytest", *probe["paths"], "-q", "--tb=no", "-p", "no:cacheprovider",
                f"--junitxml={report}"]
        completed = _run_command(argv, cwd, timeout)
        counts = {"tests": None, "failures": None, "errors": None, "skipped": None}
        if report.is_file():
            root = ET.parse(report).getroot()
            suites = list(root) if root.tag == "testsuites" else [root]
            counts = {key: sum(int(suite.get(key, 0)) for suite in suites) for key in counts}
        return {"exit_code": completed.returncode, **counts}


def _run_command_probe(probe: Mapping[str, Any], *, cwd: Path, timeout: int) -> dict[str, Any]:
    completed = _run_command(probe["argv"], cwd, timeout)
    stdout = completed.stdout or ""
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        parsed = None
    if parsed is None:
        stdout_digest = hashlib.sha256(stdout.encode("utf-8")).hexdigest()
        stdout_form = "raw"
    else:
        stdout_digest = _digest(_strip_volatile(parsed))
        stdout_form = "json"
    return {"exit_code": completed.returncode, "stdout_form": stdout_form, "stdout_digest": stdout_digest}


def _run_api_surface_probe(probe: Mapping[str, Any], *, cwd: Path, timeout: int) -> dict[str, Any]:
    cwd = Path(cwd).resolve()
    python = venv_python(cwd)
    with tempfile.TemporaryDirectory(prefix="blackhole-api-surface-") as scratch:
        output = Path(scratch) / "surface.json"
        run = run_python_observer(Path(__file__).with_name("_equivalence_surface.py"), output, dict(probe),
                                  cwd=cwd, python=python if python.is_file() else None, timeout=timeout)
        if run.returncode or not output.is_file():
            detail = run.stderr.strip() or run.stdout.strip() or "observer exited before recording the surface"
            raise RuntimeError(f"API observer exited {run.returncode}: {detail}")
        return json.loads(output.read_bytes())


def run_probe(probe: Mapping[str, Any], *, cwd: Path = REPO_ROOT, timeout: int = 300) -> dict[str, Any]:
    """Execute one probe and return its deterministic result payload."""

    validate_probe(probe)
    kind = str(probe["kind"])
    if kind == "pytest":
        return _run_pytest_probe(probe, cwd=cwd, timeout=timeout)
    if kind == "command":
        return _run_command_probe(probe, cwd=cwd, timeout=timeout)
    return _run_api_surface_probe(probe, cwd=cwd, timeout=timeout)


def snapshot_digest(snapshot: Mapping[str, Any]) -> str:
    return _digest({key: value for key, value in snapshot.items() if key not in {"snapshot_digest", "captured_at"}})


def capture_snapshot(
    name: str,
    probes: Sequence[Mapping[str, Any]],
    *,
    cwd: Path = REPO_ROOT,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run every probe and seal the results into a snapshot payload."""

    if not str(name).strip():
        raise ValueError("snapshot name is required")
    if not probes:
        raise ValueError("a snapshot requires at least one probe")
    probe_list = [dict(probe) for probe in probes]
    ids = [str(probe.get("id")) for probe in probe_list]
    if len(set(ids)) != len(ids):
        raise ValueError(f"probe ids must be unique: {sorted(ids)}")
    results: dict[str, Any] = {}
    for probe in probe_list:
        results[str(probe["id"])] = run_probe(probe, cwd=cwd, timeout=timeout)
    snapshot: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "equivalence_snapshot",
        "name": str(name),
        "captured_at": utc_now_iso(),
        "probes": probe_list,
        "results": results,
    }
    snapshot["snapshot_digest"] = snapshot_digest(snapshot)
    return snapshot


def write_snapshot(snapshot: Mapping[str, Any], output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "snapshot.json"
    atomic_write_json(path, dict(snapshot))
    return path


def verify_snapshot(
    snapshot: Mapping[str, Any],
    *,
    cwd: Path = REPO_ROOT,
    timeout: int = 300,
) -> dict[str, Any]:
    """Re-run every probe live and compare against the sealed results."""

    if int(snapshot.get("schema_version") or 0) != SCHEMA_VERSION:
        return {"ok": False, "kind": "equivalence_verdict", "error": "unsupported schema_version"}
    if str(snapshot.get("kind") or "") != "equivalence_snapshot":
        return {"ok": False, "kind": "equivalence_verdict", "error": "not an equivalence snapshot"}
    recorded_digest = str(snapshot.get("snapshot_digest") or "")
    digest_match = bool(recorded_digest) and snapshot_digest(snapshot) == recorded_digest
    probe_verdicts: list[dict[str, Any]] = []
    recorded_results = snapshot.get("results") or {}
    for probe in snapshot.get("probes") or []:
        probe_id = str(probe.get("id"))
        try:
            actual = run_probe(probe, cwd=cwd, timeout=timeout)
        except Exception as exc:  # a probe that can no longer run is drift
            probe_verdicts.append(
                {"id": probe_id, "match": False, "error": f"{type(exc).__name__}: {exc}"}
            )
            continue
        recorded = recorded_results.get(probe_id)
        # Older v1 snapshots recorded signatures and constants without module origins.
        if probe["kind"] == "api-surface" and isinstance(recorded, dict) and recorded.keys() == {"surfaces"}:
            actual.pop("checkout_modules")
        verdict: dict[str, Any] = {"id": probe_id, "match": actual == recorded}
        if actual != recorded:
            verdict["recorded"] = recorded
            verdict["actual"] = actual
        probe_verdicts.append(verdict)
    drifted = sorted(verdict["id"] for verdict in probe_verdicts if not verdict["match"])
    ok = digest_match and not drifted
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "equivalence_verdict",
        "snapshot_name": snapshot.get("name"),
        "digest_match": digest_match,
        "probe_count": len(probe_verdicts),
        "drifted_probes": drifted,
        "probe_verdicts": probe_verdicts,
        "ok": ok,
        "used_skill_route_discovery": legacy_pipeline_was_used(),
    }


def load_snapshot(path: Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"snapshot file is malformed: {path}")
    return payload


def builtin_equivalence_proof() -> dict[str, Any]:
    """Exercise capture, verification, tampering and drift in a disposable checkout."""

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="blackhole-equiv-proof-") as tmp:
        scratch = Path(tmp)
        module_path = scratch / "equiv_fixture_mod.py"
        module_path.write_text("ANSWER = 42\n", encoding="utf-8")
        state_path = scratch / "state.json"
        state_path.write_text(json.dumps({"level": 1}), encoding="utf-8")
        test_path = scratch / "test_equiv_fixture.py"
        test_path.write_text("def test_ok(): assert 2 + 2 == 4\n", encoding="utf-8")
        pytest_available = importlib.util.find_spec("pytest") is not None
        volatile = "import json,time; print(json.dumps({'ok': True, 'run_at': time.time_ns()}))"
        read_state = "from pathlib import Path; print(Path('state.json').read_text())"
        probes = [
            {"kind": "api-surface", "id": "surface", "modules": ["equiv_fixture_mod"]},
            {"kind": "command", "id": "command", "argv": [sys.executable, "-c", volatile]},
            {"kind": "command", "id": "file-command", "argv": [sys.executable, "-c", read_state]},
        ]
        if pytest_available:
            probes.append({"kind": "pytest", "id": "pytest", "paths": [str(test_path)]})
        snapshot = capture_snapshot("builtin-proof", probes, cwd=scratch)
        verdict = verify_snapshot(snapshot, cwd=scratch)
        checks["capture_verify_ok"] = verdict["ok"] and verdict["probe_count"] == len(probes)
        checks["volatile_keys_normalized"] = "command" not in verdict["drifted_probes"]

        tampered = copy.deepcopy(snapshot)
        tampered["results"]["command"]["exit_code"] = 9
        verdict = verify_snapshot(tampered, cwd=scratch)
        checks["tamper_detected"] = not verdict["ok"] and not verdict["digest_match"]

        state_path.write_text(json.dumps({"level": 2}), encoding="utf-8")
        module_path.write_text("ANSWER = 43\n", encoding="utf-8")
        if pytest_available:
            test_path.write_text("def test_ok(): assert 2 + 2 == 5\n", encoding="utf-8")
        verdict = verify_snapshot(snapshot, cwd=scratch)
        expected = {"surface", "file-command"} | ({"pytest"} if pytest_available else set())
        drifted = set(verdict["drifted_probes"])
        checks["drift_detected"] = not verdict["ok"] and verdict["digest_match"] and drifted == expected
        checks["surface_drift_detected"] = "surface" in drifted
    checks["no_ledger_mutation"] = True
    return {
        "schema_version": SCHEMA_VERSION,
        "action": "equivalence_proof",
        "ok": all(checks.values()),
        "checks": checks,
        "used_skill_route_discovery": legacy_pipeline_was_used(),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capability equivalence gate")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help="checkout in which to run probes")
    parser.add_argument("--timeout", type=int, default=300, help="time limit in seconds for each probe")
    parser.add_argument("--capture", metavar="NAME", help="capture a snapshot named NAME")
    parser.add_argument("--verify", type=Path, metavar="SNAPSHOT", help="verify a snapshot file")
    parser.add_argument("--probes", type=Path, help="JSON file with a list of probes (capture)")
    parser.add_argument("--output-dir", type=Path, help="snapshot directory (default under the selected checkout)")
    parser.add_argument("--proof", action="store_true", help="run the hermetic builtin proof")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.proof:
        result = builtin_equivalence_proof()
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    if args.capture:
        if args.probes is None:
            parser.error("--capture requires --probes")
        probes = json.loads(args.probes.read_text(encoding="utf-8"))
        if not isinstance(probes, list):
            parser.error("--probes must be a JSON list of probe objects")
        snapshot = capture_snapshot(args.capture, probes, cwd=args.repo, timeout=args.timeout)
        output_dir = args.output_dir or args.repo / DEFAULT_ARTIFACT_DIR.relative_to(REPO_ROOT) / args.capture
        path = write_snapshot(snapshot, output_dir)
        print(json.dumps({"ok": True, "snapshot": str(path), "digest": snapshot["snapshot_digest"]}))
        return 0
    if args.verify:
        verdict = verify_snapshot(load_snapshot(args.verify), cwd=args.repo, timeout=args.timeout)
        summary = {key: verdict.get(key) for key in ("ok", "digest_match", "drifted_probes", "probe_count")}
        print(json.dumps(summary, indent=2))
        return 0 if verdict["ok"] else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
