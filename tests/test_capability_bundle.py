from __future__ import annotations

import json
from pathlib import Path

import pytest

from blackhole_agent.capability_bundle import (
    BundleError,
    export_capability_bundle,
    import_capability_bundle,
    import_capability_bundle_document,
    verify_capability_bundle,
)
from blackhole_agent.capability_service import invoke_capability, load_invocable_capabilities, record_resource_quarantine

REVERSER = "capability.absorbed-text-reverser"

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
    "origin": {"kind": "fixture", "source": "tests", "commit": ""},
    "command": ["python", "tool.py"],
    "requires": ["raw_text"],
    "provides": ["reversed_text"],
    "cases": [
        {"input": {"raw_text": "blackhole"}, "expect": {"reversed_text": "elohkcalb"}},
        {"input": {"raw_text": "unbound"}, "expect": {"reversed_text": "dnuobnu"}},
    ],
}


def _source_workspace(root: Path, *, proof_exit_code: int = 0) -> None:
    tool_root = root / "capabilities" / "absorbed" / "text-reverser"
    tool_root.mkdir(parents=True)
    (tool_root / "absorption.json").write_text(json.dumps(_MANIFEST, indent=2), encoding="utf-8")
    (tool_root / "tool.py").write_text(_TOOL_PY, encoding="utf-8")
    entry = {
        "id": REVERSER, "name": "Absorbed external capability: Text Reverser", "kind": "python",
        "description": "Absorbed fixture tool.", "last_proof_exit_code": proof_exit_code,
        "last_proved_at": "2026-09-13T00:00:00Z",
    }
    ledger = {"capabilities": {REVERSER: entry}, "schema_version": 1, "updated_at": entry["last_proved_at"]}
    (root / "capabilities/ledger.json").write_text(json.dumps(ledger), encoding="utf-8")


@pytest.fixture
def bundle_path(tmp_path: Path) -> Path:
    source, path = tmp_path / "source", tmp_path / "bundle.json"
    _source_workspace(source)
    export_capability_bundle(source, REVERSER, path)
    return path


def test_export_import_roundtrip_invocable(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    _source_workspace(source)

    exported = export_capability_bundle(
        source, "capability.absorbed-text-reverser", tmp_path / "bundle.json"
    )
    assert exported["ok"] is True
    assert exported["file_count"] == 2

    summary = verify_capability_bundle(tmp_path / "bundle.json")
    assert summary["capability_id"] == "capability.absorbed-text-reverser"
    assert summary["bundle_digest"] == exported["bundle_digest"]

    imported = import_capability_bundle(tmp_path / "bundle.json", target)
    assert imported["ok"] is True
    invocable = load_invocable_capabilities(target)
    assert "capability.absorbed-text-reverser" in invocable

    outcome = invoke_capability(target, "capability.absorbed-text-reverser", {"raw_text": "portable"})
    assert outcome["output"] == {"reversed_text": "elbatrop"}


def test_import_document_roundtrip_invocable(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    bundle = json.loads(bundle_path.read_bytes())
    imported = import_capability_bundle_document(bundle, target)
    assert imported["imported"] is True
    outcome = invoke_capability(target, "capability.absorbed-text-reverser", {"raw_text": "document"})
    assert outcome["output"] == {"reversed_text": "tnemucod"}


def test_export_is_deterministic(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _source_workspace(source)
    first = export_capability_bundle(source, "capability.absorbed-text-reverser", tmp_path / "a.json")
    second = export_capability_bundle(source, "capability.absorbed-text-reverser", tmp_path / "b.json")
    assert first["bundle_digest"] == second["bundle_digest"]


def test_export_refuses_unproved_capability(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _source_workspace(source, proof_exit_code=1)
    with pytest.raises(BundleError, match="not proved"):
        export_capability_bundle(source, "capability.absorbed-text-reverser", tmp_path / "bundle.json")


def test_export_refuses_unknown_capability(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _source_workspace(source)
    with pytest.raises(BundleError, match="unknown capability"):
        export_capability_bundle(source, "capability.absorbed-missing", tmp_path / "bundle.json")


def test_import_refuses_tampered_bundle_without_writing(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    bundle = json.loads(bundle_path.read_bytes())
    record = bundle["files"]["tool.py"]
    record["content_b64"] = ("A" if record["content_b64"][0] != "A" else "B") + record["content_b64"][1:]
    (tmp_path / "tampered.json").write_text(json.dumps(bundle), encoding="utf-8")

    with pytest.raises(BundleError) as caught:
        import_capability_bundle(tmp_path / "tampered.json", target)
    assert caught.value.verdict == "tampered"
    assert not (target / "capabilities").exists()


def test_import_refuses_duplicate_registration(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    import_capability_bundle(bundle_path, target)
    with pytest.raises(BundleError, match="already registers"):
        import_capability_bundle(bundle_path, target)
    quarantine = record_resource_quarantine(target, REVERSER, {"resource": "memory"})
    again = import_capability_bundle(bundle_path, target, overwrite=True)
    assert again["ok"] is True
    assert quarantine and load_invocable_capabilities(target)[REVERSER]["quarantine"] == quarantine


def test_failed_overwrite_restores_callable_tool(tmp_path: Path, bundle_path: Path, monkeypatch) -> None:
    target = tmp_path / "target"
    _source_workspace(target)
    tool = target / "capabilities/absorbed/text-reverser/tool.py"
    original = tool.read_bytes() + b"\n# Previously installed edition\n"
    tool.write_bytes(original)
    ledger = target / "capabilities/ledger.json"
    before = ledger.read_bytes()

    def fail_write(*args):
        raise OSError("disk full")

    monkeypatch.setattr("blackhole_agent.capability_bundle.atomic_write_json", fail_write)
    with pytest.raises(OSError, match="disk full"):
        import_capability_bundle(bundle_path, target, overwrite=True)
    assert ledger.read_bytes() == before and tool.read_bytes() == original
    assert invoke_capability(target, REVERSER, {"raw_text": "tariff"})["output"] == {"reversed_text": "ffirat"}


def _reseal(payload: dict) -> dict:
    import hashlib

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {**payload, "bundle_digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def test_import_reproves_in_target_and_records_evidence(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    outcome = import_capability_bundle(bundle_path, target)
    assert outcome["reproof"] == {"cases_passed": 2, "cases_total": 2}
    ledger = json.loads((target / "capabilities" / "ledger.json").read_text(encoding="utf-8"))
    entry = ledger["capabilities"]["capability.absorbed-text-reverser"]
    assert entry["import_reproof"]["cases_passed"] == entry["import_reproof"]["cases_total"] == 2


def test_import_refuses_sealed_but_misbehaving_bundle(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    import base64
    import hashlib

    bundle = json.loads(bundle_path.read_bytes())
    payload = {key: value for key, value in bundle.items() if key != "bundle_digest"}
    # A legitimately sealed bundle whose tool contradicts its frozen cases:
    # it echoes the input instead of reversing it.
    bad_tool = b"import json,sys\nprint(json.dumps({'reversed_text': json.loads(sys.stdin.read())['raw_text']}))\n"
    payload["files"]["tool.py"] = {
        "sha256": hashlib.sha256(bad_tool).hexdigest(),
        "content_b64": base64.b64encode(bad_tool).decode("ascii"),
    }
    (tmp_path / "misbehaving.json").write_text(json.dumps(_reseal(payload)), encoding="utf-8")

    with pytest.raises(BundleError) as caught:
        import_capability_bundle(tmp_path / "misbehaving.json", target)
    assert caught.value.verdict == "reproof_failed"
    assert not (target / "capabilities" / "ledger.json").exists()
    assert not (target / "capabilities" / "absorbed" / "text-reverser").exists()
    leftover_staging = list((target / "capabilities" / "absorbed").glob(".bundle-staging-*"))
    assert leftover_staging == []


def test_import_refuses_traversal_paths(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    bundle = json.loads(bundle_path.read_bytes())
    payload = {key: value for key, value in bundle.items() if key != "bundle_digest"}
    payload["files"]["../escape.py"] = payload["files"].pop("tool.py")
    # Re-seal so only the path safety check can refuse it.
    import hashlib

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    payload["bundle_digest"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    (tmp_path / "traversal.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BundleError) as caught:
        import_capability_bundle(tmp_path / "traversal.json", target)
    assert caught.value.verdict == "unsafe_path"
    assert not (target.parent / "escape.py").exists()
