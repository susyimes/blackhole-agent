"""Invoke a transferred capability and check refusal of damaged and misbehaving bundles."""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
from pathlib import Path

_TOOL_PY = """\
import json
import sys

payload = json.loads(sys.stdin.read())
print(json.dumps({"reversed_text": payload["raw_text"][::-1]}))
"""

_MANIFEST = {
    "schema_version": 1,
    "slug": "text-reverser",
    "name": "Text Reverser (external fixture tool)",
    "version": "1.0.0",
    "origin": {"kind": "fixture", "source": "probe", "commit": ""},
    "command": ["python", "tool.py"],
    "requires": ["raw_text"],
    "provides": ["reversed_text"],
    "cases": [
        {"input": {"raw_text": "blackhole"}, "expect": {"reversed_text": "elohkcalb"}},
        {"input": {"raw_text": "unbound"}, "expect": {"reversed_text": "dnuobnu"}},
    ],
}

REVERSER = "capability.absorbed-text-reverser"


def write_source_workspace(root: Path, *, proof_exit_code: int = 0) -> None:
    tool_root = root / "capabilities" / "absorbed" / "text-reverser"
    tool_root.mkdir(parents=True)
    (tool_root / "absorption.json").write_text(json.dumps(_MANIFEST, indent=2), encoding="utf-8")
    (tool_root / "tool.py").write_text(_TOOL_PY, encoding="utf-8")
    entry = {
        "id": REVERSER, "name": "Absorbed external capability: Text Reverser", "kind": "python",
        "description": "Absorbed fixture tool providing reversed_text.", "last_proof_exit_code": proof_exit_code,
        "last_proved_at": "2026-09-13T00:00:00Z",
    }
    ledger = {"capabilities": {REVERSER: entry}, "schema_version": 1, "updated_at": entry["last_proved_at"]}
    (root / "capabilities/ledger.json").write_text(json.dumps(ledger), encoding="utf-8")


def reseal_bundle(bundle: dict) -> dict:
    payload = {key: value for key, value in bundle.items() if key != "bundle_digest"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {**payload, "bundle_digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def misbehaving_bundle(bundle: dict) -> dict:
    # The seal covers the replacement, but the replacement fails the original reversal cases.
    tool = b"import json,sys\nprint(json.dumps({'reversed_text': json.loads(sys.stdin.read())['raw_text']}))\n"
    replacement = {"sha256": hashlib.sha256(tool).hexdigest(), "content_b64": base64.b64encode(tool).decode("ascii")}
    return reseal_bundle({**bundle, "files": {**bundle["files"], "tool.py": replacement}})


def main() -> dict[str, object]:
    observed: dict[str, object] = {"family": "capability-bundle-transfer"}
    checks: dict[str, bool] = {}
    try:
        from blackhole_agent.capability_bundle import (
            BundleError,
            export_capability_bundle,
            import_capability_bundle,
        )
        from blackhole_agent.capability_service import invoke_capability
        with tempfile.TemporaryDirectory(prefix="capability-bundle-") as directory:
            base = Path(directory)
            source, target = base / "source", base / "target"
            bundle_path = base / "reverser.bundle.json"
            target.mkdir()
            write_source_workspace(source)
            exported = export_capability_bundle(source, REVERSER, bundle_path)
            checks["export_ok"] = exported.get("ok") is True

            imported = import_capability_bundle(bundle_path, target)
            checks["import_ok"] = imported.get("ok") is True
            checks["import_reproved"] = imported.get("reproof") == {"cases_passed": 2, "cases_total": 2}
            target_ledger = json.loads((target / "capabilities/ledger.json").read_bytes())
            target_entry = target_ledger["capabilities"].get(REVERSER)
            checks["registered_proved"] = (
                isinstance(target_entry, dict)
                and target_entry.get("last_proof_exit_code") == 0
                and target_entry.get("imported_bundle_digest") == exported.get("bundle_digest")
                and isinstance(target_entry.get("import_reproof"), dict)
            )

            invoked = invoke_capability(target, REVERSER, {"raw_text": "transferable"})
            checks["novel_input_executes"] = invoked.get("output", {}).get("reversed_text") == "elbarefsnart"

            def try_import(name, document):
                destination = base / name
                destination.mkdir()
                path = base / f"{name}.json"
                path.write_text(json.dumps(document), encoding="utf-8")
                try:
                    import_capability_bundle(path, destination)
                except BundleError as exc:
                    return destination, exc.verdict
                return destination, "imported"

            tampered = json.loads(bundle_path.read_bytes())
            record = tampered["files"]["tool.py"]
            record["content_b64"] = ("A" if record["content_b64"][0] != "A" else "B") + record["content_b64"][1:]
            tampered_target, observed["tamper_verdict"] = try_import("tampered", tampered)
            checks["tamper_refused"] = observed["tamper_verdict"] in {"tampered", "malformed"}
            checks["tamper_left_nothing"] = not (tampered_target / "capabilities").exists()

            bad = misbehaving_bundle(json.loads(bundle_path.read_bytes()))
            refused, observed["reproof_verdict"] = try_import("misbehaving", bad)
            checks["reproof_refused"] = observed["reproof_verdict"] == "reproof_failed"
            installed = refused / "capabilities/absorbed"
            checks["reproof_left_nothing"] = (not (refused / "capabilities/ledger.json").exists()
                                              and (not installed.exists() or not any(installed.iterdir())))
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        observed["checks"] = checks
        return {"passed": False, "observed": observed}
    observed["checks"] = checks
    observed["bundle_digest"] = exported.get("bundle_digest")
    observed["invoked_output"] = invoked.get("output")
    return {"passed": bool(all(checks.values())), "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
