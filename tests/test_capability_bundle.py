from __future__ import annotations

import json
from pathlib import Path

import pytest

from blackhole_agent.capability_bundle import (
    BundleError,
    export_capability_bundle,
    import_capability_bundle,
    import_capability_bundle_document,
    main as bundle_cli,
    verify_capability_bundle,
)
from blackhole_agent.capability_compounder import default_ledger_path, load_ledger, prove_capability, save_ledger
from blackhole_agent.capability_service import (
    capability_listing, clear_resource_quarantine, invoke_capability, load_invocable_capabilities,
    record_resource_quarantine,
)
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
    path = default_ledger_path(target)
    ledger, proof = prove_capability(load_ledger(path), REVERSER, cwd=target)
    assert proof.ok, proof.stderr
    save_ledger(path, ledger)
    assert capability_listing(target)["capabilities"][0]["bundle_digest"] == imported["bundle_digest"]
    exported = tmp_path / "active.json"
    export_capability_bundle(target, REVERSER, exported)
    assert json.loads(exported.read_bytes())["files"] == bundle["files"]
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
    bundle = json.loads(bundle_path.read_bytes())
    bundle["registration"]["description"] = "Next release"
    stale = load_ledger(default_ledger_path(target))
    prior_digest = again["bundle_digest"]
    new = import_capability_bundle_document(reseal_bundle(bundle), target, expected_bundle_digest=prior_digest)
    assert clear_resource_quarantine(target, REVERSER, {}, expected_release=prior_digest) is None
    assert record_resource_quarantine(target, REVERSER, {"resource": "cpu_time"}, expected_release=prior_digest) is None
    with pytest.raises(ValueError, match="installed bundles changed"):
        save_ledger(default_ledger_path(target), stale)
    selected = load_invocable_capabilities(target)[REVERSER]
    assert selected["bundle_digest"] == new["bundle_digest"] and selected["quarantine"] == quarantine
    assert bundle_cli(["import", str(bundle_path), "--target-root", str(target),
                       "--expected-bundle-digest", new["bundle_digest"]]) == 0
    assert capability_listing(target)["capabilities"][0]["bundle_digest"] == prior_digest


def test_failed_overwrite_restores_callable_tool(tmp_path: Path, bundle_path: Path, monkeypatch) -> None:
    target = tmp_path / "target"
    write_source_workspace(target)
    tool = target / "capabilities/absorbed/text-reverser/tool.py"
    original = tool.read_bytes() + b"\n# Previously installed edition\n"
    tool.write_bytes(original)
    ledger = target / "capabilities/ledger.json"
    legacy = export_capability_bundle(target, REVERSER, tmp_path / "legacy.json")["bundle_digest"]
    document = json.loads(ledger.read_bytes())
    document["capabilities"][REVERSER].update(origin="capability-bundle-import", imported_bundle_digest=legacy)
    ledger.write_text(json.dumps(document), encoding="utf-8")
    before = ledger.read_bytes()

    def fail_write(*args):
        raise OSError("disk full")

    with monkeypatch.context() as fault:
        fault.setattr("blackhole_agent.capability_bundle.atomic_write_json", fail_write)
        with pytest.raises(OSError, match="disk full"):
            import_capability_bundle(bundle_path, target, expected_bundle_digest=legacy)
    assert ledger.read_bytes() == before and tool.read_bytes() == original
    assert invoke_capability(target, REVERSER, {"raw_text": "tariff"})["output"] == {"reversed_text": "ffirat"}
    install = import_capability_bundle(bundle_path, target, expected_bundle_digest=legacy)
    assert capability_listing(target)["capabilities"][0]["bundle_digest"] == install["bundle_digest"]
    assert (Path(load_invocable_capabilities(target)[REVERSER]["tool_root"]) / "tool.py").read_bytes() != original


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
    assert not list((target / "capabilities").glob(".bundle-staging-*"))
    assert not (target / "capabilities" / "bundle-releases").exists()


def test_import_refuses_traversal_paths(tmp_path: Path, bundle_path: Path) -> None:
    target = tmp_path / "target"
    bundle = json.loads(bundle_path.read_bytes())
    bundle["files"]["../escape.py"] = bundle["files"].pop("tool.py")
    (tmp_path / "traversal.json").write_text(json.dumps(reseal_bundle(bundle)), encoding="utf-8")

    with pytest.raises(BundleError) as caught:
        import_capability_bundle(tmp_path / "traversal.json", target)
    assert caught.value.verdict == "unsafe_path"
    assert not (target.parent / "escape.py").exists()
