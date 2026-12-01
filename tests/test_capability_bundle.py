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
from tests.acceptance.test_capability_bundle_transfer import (
    REVERSER, misbehaving_bundle, reseal_bundle, write_source_workspace,
)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    write_source_workspace(root)
    return root


@pytest.fixture
def bundle_path(tmp_path: Path, source: Path) -> Path:
    path = tmp_path / "bundle.json"
    export_capability_bundle(source, REVERSER, path)
    return path


def test_export_import_roundtrip_invocable(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()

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


def test_export_is_deterministic(tmp_path: Path, source: Path) -> None:
    first = export_capability_bundle(source, "capability.absorbed-text-reverser", tmp_path / "a.json")
    second = export_capability_bundle(source, "capability.absorbed-text-reverser", tmp_path / "b.json")
    assert first["bundle_digest"] == second["bundle_digest"]


def test_export_refuses_unproved_capability(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_source_workspace(source, proof_exit_code=1)
    with pytest.raises(BundleError, match="not proved"):
        export_capability_bundle(source, "capability.absorbed-text-reverser", tmp_path / "bundle.json")


def test_export_refuses_unknown_capability(tmp_path: Path, source: Path) -> None:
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
    write_source_workspace(target)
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


def test_import_reproves_in_target_and_records_evidence(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    outcome = import_capability_bundle(bundle_path, target)
    assert outcome["reproof"] == {"cases_passed": 2, "cases_total": 2}
    ledger = json.loads((target / "capabilities" / "ledger.json").read_text(encoding="utf-8"))
    entry = ledger["capabilities"]["capability.absorbed-text-reverser"]
    assert entry["import_reproof"]["cases_passed"] == entry["import_reproof"]["cases_total"] == 2


def test_import_refuses_sealed_but_misbehaving_bundle(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    bundle = json.loads(bundle_path.read_bytes())
    (tmp_path / "misbehaving.json").write_text(json.dumps(misbehaving_bundle(bundle)), encoding="utf-8")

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
    bundle["files"]["../escape.py"] = bundle["files"].pop("tool.py")
    (tmp_path / "traversal.json").write_text(json.dumps(reseal_bundle(bundle)), encoding="utf-8")

    with pytest.raises(BundleError) as caught:
        import_capability_bundle(tmp_path / "traversal.json", target)
    assert caught.value.verdict == "unsafe_path"
    assert not (target.parent / "escape.py").exists()
