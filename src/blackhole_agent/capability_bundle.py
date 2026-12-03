"""Transfer a proved capability's files and registration in one SHA-256-sealed bundle.

Imports verify the payload, re-run its frozen cases in private staging and
publish the tool against the current ledger. Independent proofs can overlap.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Mapping, Sequence

from blackhole_agent.capability_absorption import SLUG_PATTERN, _file_digest, load_manifest
from blackhole_agent.capability_compounder import (
    ACTIVE_CAPABILITY_ENV, REPO_ROOT_ENV, atomic_write_json, default_ledger_path, live_ledger_guard, utc_now_iso,
)
from blackhole_agent.capability_service import (
    ABSORBED_ID_PREFIX,
    installed_tool_root,
    tool_execution_slot,
    _run_governed_case,
)
from blackhole_agent.durable_state import durable_read_path, durable_write_path
from blackhole_agent.process_capture import ResourceLimits

REPROOF_TIMEOUT_SECONDS = 30
REPROOF_LIMITS = ResourceLimits(
    memory_bytes=256 << 20,
    max_processes=32,
    cpu_seconds=25,
)

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_KIND = "capability-bundle"
# Ledger entry fields copied verbatim into the bundle's registration record.
_ENTRY_FIELDS = (
    "name",
    "kind",
    "description",
    "dependencies",
    "tags",
    "capability_delta",
)


class BundleError(Exception):
    """Fail-closed bundle refusal; ``verdict`` is the machine-readable reason."""

    def __init__(self, verdict: str, detail: str) -> None:
        super().__init__(detail)
        self.verdict = verdict
        self.detail = detail


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _load_ledger_document(root: Path) -> dict[str, Any]:
    path = durable_read_path(default_ledger_path(root))
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"capabilities": {}, "schema_version": 1, "updated_at": ""}
    except json.JSONDecodeError as exc:
        raise BundleError("target_ledger_unreadable", f"target ledger is not valid JSON: {exc}")
    if not isinstance(document, dict) or not isinstance(document.get("capabilities"), dict):
        raise BundleError("target_ledger_unreadable", "target ledger has no capabilities object")
    return document


def _iter_tool_files(tool_root: Path) -> list[Path]:
    return sorted(path for path in tool_root.rglob("*") if path.is_file())


def export_capability_bundle(root: Path, capability_id: str, out_path: Path) -> dict[str, Any]:
    """Export one proved absorbed capability as a digest-sealed bundle file."""

    root = Path(root)
    document = _load_ledger_document(root)
    entry = document["capabilities"].get(capability_id)
    if not isinstance(entry, dict):
        raise BundleError("unknown_capability", f"unknown capability: {capability_id}")
    if not capability_id.startswith(ABSORBED_ID_PREFIX):
        raise BundleError("not_absorbed", f"only absorbed capabilities are exportable: {capability_id}")
    if entry.get("last_proof_exit_code") != 0:
        raise BundleError("not_proved", f"capability is not proved: {capability_id}")
    slug = capability_id[len(ABSORBED_ID_PREFIX):]
    try:
        tool_root = durable_read_path(installed_tool_root(root, slug, entry.get("bundle_revision")))
        manifest = load_manifest(tool_root)
    except ValueError as exc:
        raise BundleError("manifest_invalid", f"vendored manifest is not loadable: {exc}")
    files: dict[str, dict[str, Any]] = {}
    for path in _iter_tool_files(tool_root):
        relative = path.relative_to(tool_root).as_posix()
        content = path.read_bytes()
        files[relative] = {
            "sha256": hashlib.sha256(content).hexdigest(),
            "content_b64": base64.b64encode(content).decode("ascii"),
        }
    registration = {field: entry[field] for field in _ENTRY_FIELDS if field in entry}
    registration["last_proved_at"] = str(entry.get("last_proved_at") or "")
    payload = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "capability_id": capability_id,
        "slug": slug,
        "requires": [str(key) for key in manifest["requires"]],
        "provides": [str(key) for key in manifest["provides"]],
        "registration": registration,
        "files": files,
    }
    bundle = {**payload, "bundle_digest": _digest(payload)}
    atomic_write_json(Path(out_path), bundle)
    return {
        "ok": True,
        "capability_id": capability_id,
        "bundle": str(out_path),
        "bundle_digest": bundle["bundle_digest"],
        "file_count": len(files),
    }


def _verify_bundle(bundle: Any) -> dict[str, Any]:
    if not isinstance(bundle, dict):
        raise BundleError("malformed", "bundle must be a JSON object")
    if int(bundle.get("schema_version") or 0) != BUNDLE_SCHEMA_VERSION:
        raise BundleError("unsupported_schema", f"unsupported bundle schema_version: {bundle.get('schema_version')!r}")
    if bundle.get("kind") != BUNDLE_KIND:
        raise BundleError("malformed", f"bundle kind must be {BUNDLE_KIND!r}")
    seal = bundle.get("bundle_digest")
    if not isinstance(seal, str) or not seal:
        raise BundleError("malformed", "bundle has no bundle_digest")
    payload = {key: value for key, value in bundle.items() if key != "bundle_digest"}
    if _digest(payload) != seal:
        raise BundleError("tampered", "bundle payload does not match its bundle_digest seal")
    capability_id = str(payload.get("capability_id") or "")
    slug = str(payload.get("slug") or "")
    if not capability_id.startswith(ABSORBED_ID_PREFIX) or capability_id[len(ABSORBED_ID_PREFIX):] != slug:
        raise BundleError("tampered", "capability_id and slug disagree")
    if not SLUG_PATTERN.fullmatch(slug):
        raise BundleError("malformed", "invalid capability slug")
    files = payload.get("files")
    if not isinstance(files, dict) or not files:
        raise BundleError("malformed", "bundle carries no files")
    for relative, record in files.items():
        path = PurePosixPath(relative)
        if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in relative or PureWindowsPath(relative).drive:
            raise BundleError("unsafe_path", f"unsafe bundle member path: {relative!r}")
        if not isinstance(record, dict):
            raise BundleError("malformed", f"bundle member {relative!r} is not an object")
        try:
            content = base64.b64decode(str(record.get("content_b64") or ""), validate=True)
        except ValueError as exc:
            raise BundleError("malformed", f"bundle member {relative!r} content is not base64: {exc}")
        if hashlib.sha256(content).hexdigest() != record.get("sha256"):
            raise BundleError("tampered", f"bundle member {relative!r} content does not match its sha256")
    registration = payload.get("registration")
    if not isinstance(registration, dict):
        raise BundleError("malformed", "bundle registration record must be an object")
    return payload


def _read_bundle(path: Path) -> Any:
    try:
        return json.loads(durable_read_path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BundleError("malformed", f"bundle is not readable JSON: {exc}") from exc


def verify_capability_bundle(bundle_path: Path) -> dict[str, Any]:
    """Verify a bundle file and return its identity summary."""
    bundle = _read_bundle(bundle_path)
    payload = _verify_bundle(bundle)
    return {
        "ok": True,
        "capability_id": payload["capability_id"],
        "bundle_digest": bundle["bundle_digest"],
        "file_count": len(payload["files"]),
        "requires": payload["requires"],
        "provides": payload["provides"],
    }


def _reproof_staged_tree(
    staging: Path, manifest: Mapping[str, Any], *, root: Path
) -> dict[str, Any]:
    """Re-execute every frozen case in the staged tree under governed bounds."""

    results = [
        _run_governed_case(
            staging,
            manifest["command"],
            case,
            REPROOF_LIMITS,
            REPROOF_TIMEOUT_SECONDS,
            root=root,
        )
        for case in manifest["cases"]
    ]
    failures = [
        {"case": index, "error": result.get("error", "unknown")}
        for index, result in enumerate(results)
        if not result.get("ok")
    ]
    if failures:
        raise BundleError("reproof_failed", f"import-time re-proof failed in target checkout: {failures}")
    return {"cases_passed": len(results), "cases_total": len(results)}


def prove_installed_bundle() -> dict[str, Any]:
    """Replay the selected edition's frozen cases when the typed ledger requests a proof."""
    root = Path(os.environ.get(REPO_ROOT_ENV) or Path.cwd()).resolve()
    capability_id = os.environ.get(ACTIVE_CAPABILITY_ENV, "")
    entry = _load_ledger_document(root)["capabilities"].get(capability_id, {})
    if entry.get("origin") != "capability-bundle-import" or not capability_id.startswith(ABSORBED_ID_PREFIX):
        raise BundleError("unknown_capability", f"no bundle installed for {capability_id}")
    slug = capability_id[len(ABSORBED_ID_PREFIX):]
    tree = durable_read_path(installed_tool_root(root, slug, entry.get("bundle_revision")))
    with tool_execution_slot(root):
        return {"ok": True, **_reproof_staged_tree(tree, load_manifest(tree), root=root)}


def _check_target(document: dict[str, Any], capability_id: str, overwrite: bool, expected: str | None) -> None:
    current = document["capabilities"].get(capability_id)
    if expected is not None:
        if not isinstance(current, dict) or current.get("imported_bundle_digest") != expected:
            raise BundleError("bundle_version_conflict", f"{capability_id} is no longer on the expected bundle")
    elif not overwrite and capability_id in document["capabilities"]:
        raise BundleError("duplicate", f"target ledger already registers {capability_id}")


def import_capability_bundle_document(
    bundle: Any, target_root: Path, *, overwrite: bool = False, expected_bundle_digest: str | None = None,
) -> dict[str, Any]:
    """Prove a release privately and atomically select it for subsequent invocations."""
    payload = _verify_bundle(bundle)
    seal, capability_id, slug = bundle["bundle_digest"], str(payload["capability_id"]), str(payload["slug"])
    target_root = Path(target_root)
    if expected_bundle_digest is not None and (
        not isinstance(expected_bundle_digest, str) or not re.fullmatch("[0-9a-f]{64}", expected_bundle_digest)
    ):
        raise BundleError("malformed", "expected_bundle_digest must be a lowercase SHA-256 digest")
    _check_target(_load_ledger_document(target_root), capability_id, overwrite, expected_bundle_digest)
    release = durable_write_path(installed_tool_root(target_root, slug, seal))
    store = durable_write_path(target_root / "capabilities")
    store.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bundle-staging-", dir=store) as directory:
        staging = Path(directory) / "new"
        for relative, record in payload["files"].items():
            destination = staging / PurePosixPath(relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(base64.b64decode(record["content_b64"]))
        try:
            manifest = load_manifest(staging)
        except ValueError as exc:
            raise BundleError("manifest_invalid", f"staged manifest is invalid: {exc}")
        if manifest["slug"] != slug:
            raise BundleError("manifest_invalid", "staged manifest and bundle slugs disagree")
        reproof = _reproof_staged_tree(staging, manifest, root=target_root)
        with live_ledger_guard(target_root):
            document = _load_ledger_document(target_root)
            _check_target(document, capability_id, overwrite, expected_bundle_digest)
            current = document["capabilities"].get(capability_id)
            now = utc_now_iso()
            registration = {
                **{k: v for k, v in payload["registration"].items() if k in _ENTRY_FIELDS or k == "last_proved_at"},
                "id": capability_id, "last_proof_exit_code": 0,
                "origin": "capability-bundle-import", "imported_bundle_digest": seal, "bundle_revision": seal,
                "import_reproof": {**reproof, "proved_at": now}, "imported_at": now, "updated_at": now,
            }
            if isinstance(current, dict):
                for field in ("resource_limits", "resource_quarantine"):
                    if field in current:
                        registration[field] = current[field]
            document["capabilities"][capability_id] = registration
            document["updated_at"] = now
            if release.exists():
                actual = {p.relative_to(release).as_posix(): _file_digest(p) for p in _iter_tool_files(release)}
                if actual != {name: row["sha256"] for name, row in payload["files"].items()}:
                    raise BundleError("damaged_release", f"retained files differ from bundle {seal}")
            else:
                release.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(release)
            # A crash before this write leaves a reusable tree. Readers of the old
            # catalog still own a complete release, even if they are in another process.
            atomic_write_json(default_ledger_path(target_root), document)
    return {
        "ok": True,
        "imported": True,
        "capability_id": capability_id,
        "target_root": str(target_root),
        "bundle_digest": seal,
        "file_count": len(payload["files"]),
        "reproof": reproof,
    }


def import_capability_bundle(
    bundle_path: Path, target_root: Path, *, overwrite: bool = False, expected_bundle_digest: str | None = None,
) -> dict[str, Any]:
    """Install a bundle file into the target checkout after local re-proof."""

    return import_capability_bundle_document(
        _read_bundle(bundle_path), target_root, overwrite=overwrite, expected_bundle_digest=expected_bundle_digest,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="export/import digest-sealed capability bundles")
    sub = parser.add_subparsers(dest="action", required=True)
    export_cmd = sub.add_parser("export")
    export_cmd.add_argument("capability_id")
    export_cmd.add_argument("out_path", type=Path)
    export_cmd.add_argument("--root", type=Path, default=Path.cwd())
    import_cmd = sub.add_parser("import")
    import_cmd.add_argument("bundle_path", type=Path)
    import_cmd.add_argument("--target-root", type=Path, required=True)
    replacement = import_cmd.add_mutually_exclusive_group()
    replacement.add_argument("--overwrite", action="store_true")
    replacement.add_argument("--expected-bundle-digest", help="replace only the specified installed release")
    verify_cmd = sub.add_parser("verify")
    verify_cmd.add_argument("bundle_path", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "export":
            outcome = export_capability_bundle(args.root, args.capability_id, args.out_path)
        elif args.action == "import":
            outcome = import_capability_bundle(args.bundle_path, args.target_root, overwrite=args.overwrite,
                                               expected_bundle_digest=args.expected_bundle_digest)
        else:
            outcome = verify_capability_bundle(args.bundle_path)
    except BundleError as exc:
        print(json.dumps({"ok": False, "verdict": exc.verdict, "detail": exc.detail}))
        return 1
    print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
