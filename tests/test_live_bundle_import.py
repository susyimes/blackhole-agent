from __future__ import annotations

import json
from pathlib import Path

import pytest

from blackhole_agent.capability_bundle import export_capability_bundle
from blackhole_agent.capability_service import (
    InvocationError,
    import_bundle_http_request,
    invoke_capability,
    resolve_bundle_import,
)
from tests.acceptance.test_bundle_import import _SHOUT_TOOL, _write_tool


@pytest.fixture
def bundle(tmp_path: Path) -> dict:
    source, path = tmp_path / "source", tmp_path / "bundle.json"
    _write_tool(source, "bundle-shout", "Bundle shout", _SHOUT_TOOL, "text", "shout_output",
                [("hi", "HI!"), ("ok", "OK!")])
    export_capability_bundle(source, "capability.absorbed-bundle-shout", path)
    return json.loads(path.read_bytes())


def test_resolve_bundle_import_flag_and_env() -> None:
    assert resolve_bundle_import(False, env={}) is False
    assert resolve_bundle_import(True, env={}) is True
    assert resolve_bundle_import(False, env={"BLACKHOLE_BUNDLE_IMPORT": "1"}) is True
    assert resolve_bundle_import(False, env={"BLACKHOLE_BUNDLE_IMPORT": "no"}) is False


def test_http_helper_refuses_when_disabled(tmp_path: Path) -> None:
    with pytest.raises(InvocationError) as exc:
        import_bundle_http_request(tmp_path, {"kind": "capability-bundle"}, enabled=False)
    assert exc.value.status == 400
    assert exc.value.error == "bundle_disabled"


def test_http_helper_imports_and_invokes(tmp_path: Path, bundle: dict) -> None:
    target = tmp_path / "target"

    outcome = import_bundle_http_request(target, bundle, enabled=True)
    assert outcome["ok"] is True
    assert outcome["imported"] is True
    assert outcome["capability_id"] == "capability.absorbed-bundle-shout"

    invoked = invoke_capability(
        target, "capability.absorbed-bundle-shout", {"text": "blackhole unbound"}
    )
    assert invoked["output"] == {"shout_output": "BLACKHOLE UNBOUND!"}


def test_http_helper_refuses_tampered_payload(tmp_path: Path, bundle: dict) -> None:
    target = tmp_path / "target"
    record = bundle["files"]["tool.py"]
    record["content_b64"] = ("A" if record["content_b64"][0] != "A" else "B") + record["content_b64"][1:]

    with pytest.raises(InvocationError) as exc:
        import_bundle_http_request(target, bundle, enabled=True)
    assert exc.value.status == 400
    assert exc.value.error == "tampered"
    assert not (target / "capabilities").exists()
