"""Transfer a proved capability's files and registration in one SHA-256-sealed bundle.

Imports verify the payload, re-run its frozen cases in private staging and
publish the tool against the current ledger. Independent proofs can overlap.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Mapping, Sequence

from blackhole_agent.capability_absorption import SLUG_PATTERN, load_manifest
from blackhole_agent.capability_compounder import atomic_write_json, default_ledger_path, utc_now_iso
from blackhole_agent.capability_service import (
    ABSORBED_ID_PREFIX,
    absorbed_root,
    live_ledger_guard,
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
    tool_root = durable_read_path(absorbed_root(root) / slug)
    try:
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


def _check_duplicate(document: dict[str, Any], capability_id: str, overwrite: bool) -> None:
    if not overwrite and capability_id in document["capabilities"]:
        raise BundleError("duplicate", f"target ledger already registers {capability_id}")


def import_capability_bundle_document(
    bundle: Any, target_root: Path, *, overwrite: bool = False
) -> dict[str, Any]:
    """Verify, prove and install a bundle supplied by either the HTTP service or the CLI."""
    payload = _verify_bundle(bundle)
    seal = str(bundle.get("bundle_digest") or "")
    capability_id = str(payload["capability_id"])
    slug = str(payload["slug"])
    target_root = Path(target_root)
    _check_duplicate(_load_ledger_document(target_root), capability_id, overwrite)
    tool_root = durable_write_path(absorbed_root(target_root) / slug)
    tool_root.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".bundle-staging-", dir=tool_root.parent))
    staging, previous = work / "new", work / "previous"
    try:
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
            _check_duplicate(document, capability_id, overwrite)
            current = document["capabilities"].get(capability_id)
            now = utc_now_iso()
            registration = {
                **payload["registration"], "id": capability_id, "last_proof_exit_code": 0,
                "origin": "capability-bundle-import", "imported_bundle_digest": seal,
                "import_reproof": {**reproof, "proved_at": now}, "imported_at": now, "updated_at": now,
            }
            if isinstance(current, dict):
                for field in ("resource_limits", "resource_quarantine"):
                    if field in current:
                        registration[field] = current[field]
            document["capabilities"][capability_id] = registration
            document["updated_at"] = now
            if tool_root.exists():
                tool_root.rename(previous)
            try:
                staging.rename(tool_root)
                atomic_write_json(default_ledger_path(target_root), document)
            except BaseException:
                if not staging.exists():
                    tool_root.rename(staging)
                if previous.exists():
                    previous.rename(tool_root)
                raise
        shutil.rmtree(previous, ignore_errors=True)
    finally:
        # Keep the original tree available for recovery if a rollback itself failed.
        if not previous.exists():
            shutil.rmtree(work, ignore_errors=True)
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
    bundle_path: Path, target_root: Path, *, overwrite: bool = False
) -> dict[str, Any]:
    """Install a bundle file into the target checkout after local re-proof."""

    return import_capability_bundle_document(_read_bundle(bundle_path), target_root, overwrite=overwrite)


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
    import_cmd.add_argument("--overwrite", action="store_true")
    verify_cmd = sub.add_parser("verify")
    verify_cmd.add_argument("bundle_path", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "export":
            outcome = export_capability_bundle(args.root, args.capability_id, args.out_path)
        elif args.action == "import":
            outcome = import_capability_bundle(args.bundle_path, args.target_root, overwrite=args.overwrite)
        else:
            outcome = verify_capability_bundle(args.bundle_path)
    except BundleError as exc:
        print(json.dumps({"ok": False, "verdict": exc.verdict, "detail": exc.detail}))
        return 1
    print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
