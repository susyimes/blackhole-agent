"""Run the goal stack on independent copies of one committed Git snapshot.

Two copies exercise the watchdog, application and synthesis modules to check
determinism. A third copy has its routing capability marked red to exercise
drift detection. The portable report can be regraded from the recorded results.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Mapping, NamedTuple, Sequence

from blackhole_agent.capability_compounder import (
    atomic_write_json,
    legacy_pipeline_was_used,
    utc_now_iso,
)
from blackhole_agent.durable_state import durable_read_path
from blackhole_agent.revision_checkout import local_object_env

SCHEMA_VERSION = 1

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACT_DIR = "artifacts/capability-portability"
LATEST_POINTER = REPO_ROOT / DEFAULT_ARTIFACT_DIR / "latest-portability.json"

ARCHIVE_PATHS = ("src", "tests", "capabilities", "schemas", "pyproject.toml")


def _digest(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _native_path(path: Path) -> Path:
    """Use extended-length paths for filesystem operations on Windows."""

    absolute = str(path.resolve())
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        absolute = "\\\\?\\UNC\\" + absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute
    return Path(absolute)


def _nul_records(listing: BinaryIO) -> Iterator[bytes]:
    tail = b""
    while chunk := listing.read(65536):
        *entries, tail = (tail + chunk).split(b"\0")
        yield from entries
    if tail:
        raise ValueError("incomplete Git tree listing")


def _windows_reserved(name: str) -> bool:
    if check := getattr(os.path, "isreserved", None):
        return check(name)
    return any(part.endswith((" ", ".")) or Path(part).is_reserved() for part in name.split("/"))


def _relative_name(raw: bytes) -> str:
    name = os.fsdecode(raw)
    parts = name.split("/")
    if ("\\" in name or ":" in name or any(part.casefold() in {"", ".", "..", ".git"} for part in parts)
            or os.name == "nt" and _windows_reserved(name)):
        raise ValueError(f"unsupported snapshot path: {name!r}")
    return name


def _tree_entries(listing: BinaryIO) -> Iterator[tuple[bytes, bytes, str]]:
    for entry in _nul_records(listing):
        meta, raw = entry.split(b"\t", 1)
        mode, _, oid = meta.split()
        yield mode, oid, _relative_name(raw)


def _write_blob(stream: BinaryIO, oid: bytes, path: Path) -> None:
    header = stream.readline(256).split()
    if len(header) != 3 or header[:2] != [oid, b"blob"] or not header[2].isdigit():
        raise ValueError(f"Git blob unavailable for {path.name!r}: {oid.decode()}")
    remaining = int(header[2])
    with path.open("xb") as out:
        while remaining:
            chunk = stream.read(min(262144, remaining))
            if not chunk:
                raise ValueError(f"incomplete Git blob {oid.decode()}")
            out.write(chunk)
            remaining -= len(chunk)
    if stream.read(1) != b"\n":
        raise ValueError(f"incomplete Git blob {oid.decode()}")


def _export_tree(stage: Path, git: list[str], env: dict[str, str], commit: str,
                 paths: Sequence[str]) -> tuple[int, dict[str, str]]:
    count = 0
    links = {}
    missing = set(paths)
    # Spool both lists so Git can stream ahead without buffering a vendor tree in Python.
    with tempfile.TemporaryFile() as listing, tempfile.TemporaryFile() as requests:
        subprocess.run([*git, "ls-tree", "--full-tree", "-rtz", commit, "--", *paths],
                       env=env, stdout=listing, check=True)
        listing.seek(0)
        for mode, oid, name in _tree_entries(listing):
            missing.discard(name)
            if mode in (b"040000", b"160000"):
                (stage / name).mkdir()
                if mode == b"160000":
                    links[name] = oid.decode("ascii")
            elif mode in (b"100644", b"100755"):
                requests.write(oid + b"\n")
                count += 1
            else:
                raise ValueError(f"unsupported snapshot mode {mode.decode()} for {name!r}")
        if missing:
            raise ValueError(f"missing snapshot paths: {', '.join(sorted(missing))}")
        listing.seek(0)
        requests.seek(0)
        command = [*git, "cat-file", "--batch", "--buffer"]
        with subprocess.Popen(command, env=env, stdin=requests, stdout=subprocess.PIPE) as blobs:
            assert blobs.stdout is not None
            for mode, oid, name in _tree_entries(listing):
                if mode in (b"100644", b"100755"):
                    target = stage / name
                    _write_blob(blobs.stdout, oid, target)
                    if mode == b"100755" and os.name != "nt":
                        target.chmod(0o755)
            if code := blobs.wait():
                raise subprocess.CalledProcessError(code, command)
    return count, links


class _ReleaseTree(NamedTuple):
    mount: Path
    git: list[str]
    commit: str
    fallback_stores: tuple[Path, ...] = ()


def _submodule_sources(parent: _ReleaseTree, env: dict[str, str], links: dict[str, str]) -> Iterator[_ReleaseTree]:
    config = subprocess.run([*parent.git, "config", "--no-includes", "--null", "--blob", f"{parent.commit}:.gitmodules",
                             "--get-regexp", r"^submodule\..*\.path$"], env=env, capture_output=True)
    names: dict[str, list[bytes]] = {}
    if config.returncode == 0:
        for record in config.stdout.split(b"\0")[:-1]:
            key, _, path = record.partition(b"\n")
            names.setdefault(os.fsdecode(path), []).append(key[len(b"submodule."):-len(b".path")])
    # Linked worktrees can have private module stores or use objects populated in the primary checkout.
    stores = []
    for option in ("--git-dir", "--git-common-dir"):
        location = subprocess.check_output([*parent.git, "rev-parse", "--path-format=absolute", option], env=env)
        stores.append(Path(os.fsdecode(location.removesuffix(b"\n"))) / "modules")
    for path, pin in links.items():
        mount = parent.mount / path
        label = f"submodule {mount.as_posix()} at {pin}"
        candidates = names.get(path, [])
        if len(candidates) != 1:
            raise ValueError(f"No unique .gitmodules entry for {label}")
        name = _relative_name(candidates[0])
        directories = []
        for store in dict.fromkeys([*stores, *parent.fallback_stores]):
            directory = (store / name).resolve()
            if directory.is_relative_to(store.resolve()) and directory.is_dir():
                directories.append(directory)
        for directory in directories:
            # The stored core.worktree may have been removed by deinit.
            source = ["git", f"--git-dir={directory}", "--work-tree=."]
            obj = subprocess.run([*source, "cat-file", "-t", pin], env=env, capture_output=True)
            if obj.returncode == 0 and obj.stdout.strip() == b"commit":
                # A nonrecursive initialization here may leave grandchildren only in another worktree's store.
                yield _ReleaseTree(mount, source, pin, tuple(repo / "modules" for repo in directories))
                break
        else:
            raise ValueError(f"Missing local commit for {label}")


_LFS_VERSIONS = {b"version https://git-lfs.github.com/spec/v1", b"version https://hawser.github.com/spec/v1",
                 b"version http://git-media.io/v/2"}


def _materialize_pointer(target: Path, name: str, objects: Path) -> bool:
    with target.open("rb") as pointer:
        data = pointer.read(1024)
    version, _, fields = data.replace(b"\r\n", b"\n").partition(b"\n")
    if version not in _LFS_VERSIONS:
        if version.startswith(b"version https://git-lfs.github.com/spec/"):
            raise ValueError(f"Unsupported Git LFS version for {name!r}")
        return False  # Empty assets and files already stored as ordinary Git blobs are ready to use.
    match = re.fullmatch(rb"oid sha256:([a-f0-9]{64})\nsize (0|[1-9][0-9]*)\n", fields)
    if len(data) == 1024 or not match:
        raise ValueError(f"Unsupported or malformed Git LFS pointer for {name!r}")
    oid, remaining = match[1].decode("ascii"), int(match[2])
    obj = objects / oid[:2] / oid[2:4] / oid
    label = f"Git LFS object {oid} for {name!r}"
    if not obj.is_file():
        raise ValueError(f"Missing {label}")
    digest = hashlib.sha256()
    with obj.open("rb") as source, target.open("wb") as out:
        while remaining and (block := source.read(min(remaining, 1024 * 1024))):
            digest.update(block)
            out.write(block)
            remaining -= len(block)
        if remaining or source.read(1) or digest.hexdigest() != oid:
            raise ValueError(f"Size or SHA-256 mismatch in {label}")
    return True


def _materialize_lfs(stage: Path, git: list[str], env: dict[str, str], commit: str, paths: Sequence[str]) -> int:
    def query(*args: str) -> str:
        return os.fsdecode(subprocess.check_output([*git, *args], env=env).removesuffix(b"\n"))

    common = Path(query("rev-parse", "--path-format=absolute", "--git-common-dir"))
    storage = query("config", "--default", "lfs", "--get", "lfs.storage") or "lfs"
    objects = common / storage / "objects"
    # An empty Git directory excludes uncommitted info/attributes, which outranks even --attr-source.
    isolated = dict(env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    object_format = query("rev-parse", "--show-object-format")
    filters = [f":(top,attr:filter=lfs){path}" for path in paths or ("",)]
    command = ["git", "-c", f"core.attributesFile={os.devnull}", "--attr-source=" + commit,
               "ls-files", "--with-tree=" + commit, "-z", "--", *filters]
    count = 0
    with tempfile.TemporaryDirectory(prefix="release-attributes-") as view, tempfile.TemporaryFile() as listing:
        subprocess.run(["git", "init", "--bare", "-q", "--template=", f"--object-format={object_format}"],
                       cwd=view, env=isolated, check=True)
        subprocess.run(command, cwd=view, env=dict(isolated, GIT_OBJECT_DIRECTORY=str(common / "objects")),
                       stdout=listing, check=True)
        listing.seek(0)
        for raw in _nul_records(listing):
            name = os.fsdecode(raw)
            target = stage / name
            if target.is_file() and _materialize_pointer(target, name, objects):
                count += 1
    return count


def checkout_pristine_source(dest: Path, *, repo: Path | None = None, revision: str = "HEAD",
                             materialize_lfs: bool = False, recurse_submodules: bool = False) -> dict[str, Any]:
    """Export a pinned release and its requested dependencies using only local Git storage."""
    root = _native_path(dest.parent) / dest.name
    if os.path.lexists(root):
        info = root.lstat()
        linked = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if linked or not stat.S_ISDIR(info.st_mode) or any(root.iterdir()):
            raise FileExistsError("pristine checkout destination must be empty")
    git = ["git", "-C", str(repo or REPO_ROOT)]
    env = local_object_env()
    commit = subprocess.check_output([*git, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
                                     env=env).decode("ascii").strip()
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pristine-", dir=root.parent) as work:
        stage = Path(work) / "tree"
        stage.mkdir()
        pending = [_ReleaseTree(Path(), git, commit)]
        count = lfs_files = 0
        submodules = {}
        while pending:
            source = pending.pop()
            output = stage / source.mount
            paths = () if source.mount.parts else ARCHIVE_PATHS
            try:
                written, links = _export_tree(output, source.git, env, source.commit, paths)
                count += written
                if materialize_lfs:
                    lfs_files += _materialize_lfs(output, source.git, env, source.commit, paths)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                if source.mount.parts:
                    raise ValueError(f"Submodule {source.mount.as_posix()} at {source.commit}: {error}") from error
                raise
            if recurse_submodules and links:
                pending.extend(_submodule_sources(source, env, links))
            if source.mount.parts:
                submodules[source.mount.as_posix()] = source.commit
        if root.exists():
            root.rmdir()
        stage.rename(root)
    details: dict[str, Any] = {"lfs_files": lfs_files} if materialize_lfs else {}
    if recurse_submodules:
        details["submodules"] = submodules
    return {"dest": str(dest), "file_count": count, "commit": commit, **details}


def _module_summary(checkout: Path, plane: str, fields: tuple[str, ...], grade_fields: tuple[str, ...] = ()) -> dict:
    src = checkout / "src"
    package = src / "blackhole_agent"
    module = f"capability_{plane}"
    summary = {}
    code = 1
    # A release missing the implementation must not run the installed controller's copy.
    if (package / "__init__.py").is_file() and (package / f"{module}.py").is_file():
        run = subprocess.run([sys.executable, "-m", f"blackhole_agent.{module}", "--run"], cwd=checkout,
                             env=dict(os.environ, PYTHONPATH=str(src), PYTHONIOENCODING="utf-8"),
                             capture_output=True, encoding="utf-8", errors="replace", timeout=180)
        code = run.returncode
        stdout = run.stdout.strip()
        for output in (stdout, stdout.rpartition("\n")[2]):
            try:
                parsed = json.loads(output)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                summary = parsed
                break
    grade = summary.get(plane) or {}
    return {"exit_code": code, "ok": bool(summary.get("ok")), **{key: summary.get(key) for key in fields},
            **{key: grade.get(key) for key in grade_fields}}


def _watchdog_summary(checkout: Path) -> dict[str, Any]:
    result = _module_summary(checkout, "watchdog", ("healthy_count", "goal_count", "drifted_goals", "report_digest"))
    result["drifted_goals"] = sorted(result["drifted_goals"] or [])
    return result


def _application_summary(checkout: Path) -> dict[str, Any]:
    return _module_summary(checkout, "application", (), ("application_score", "task_count", "unsolvable_count"))


def _synthesis_summary(checkout: Path) -> dict[str, Any]:
    return _module_summary(checkout, "synthesis", ("report_digest",), ("synthesis_score", "task_count"))


def _stamp_capability_red(checkout: Path, capability_id: str) -> None:
    ledger_path = checkout / "capabilities" / "ledger.json"
    payload = json.loads(ledger_path.read_text(encoding="utf-8"))
    payload["capabilities"][capability_id]["last_proof_exit_code"] = 1
    payload["capabilities"][capability_id]["last_proved_at"] = ""
    ledger_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_portability_plane(*, repo: Path | None = None, revision: str = "HEAD",
                          materialize_lfs: bool = False, recurse_submodules: bool = False) -> dict[str, Any]:
    """Run both clean trials and the drift control on one resolved release."""

    with tempfile.TemporaryDirectory(
        prefix="capability-portability-", dir=_native_path(Path(tempfile.gettempdir()))
    ) as tmp:
        base = Path(tmp)
        checkout_a = base / "checkout-a"
        checkout_b = base / "checkout-b"
        checkout_c = base / "checkout-c"

        snapshot = checkout_pristine_source(checkout_a, repo=repo, revision=revision, materialize_lfs=materialize_lfs,
                                           recurse_submodules=recurse_submodules)
        shutil.copytree(checkout_a, checkout_b)
        shutil.copytree(checkout_a, checkout_c)
        checkouts = {
            name: {"watchdog": _watchdog_summary(path), "application": _application_summary(path),
                   "synthesis": _synthesis_summary(path)}
            for name, path in (("pristine_a", checkout_a), ("pristine_b", checkout_b))
        }
        checkouts["pristine_a"]["archive"] = snapshot
        _stamp_capability_red(checkout_c, "domain.tool-routing")
        checkouts["corrupted"] = {"watchdog": _watchdog_summary(checkout_c)}
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "capability_portability_plane",
        "run_at": utc_now_iso(),
        "checkouts": checkouts,
        **_grade_report(checkouts),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
    }


def write_portability_report(report: Mapping[str, Any], output_dir: Path, *, repo: Path | None = None) -> dict[str, Any]:
    """Seal the portability report artifact and refresh the latest pointer."""

    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(output_dir / "report.json", dict(report))
    pointer = (repo / DEFAULT_ARTIFACT_DIR / LATEST_POINTER.name) if repo is not None else LATEST_POINTER
    if output_dir.resolve().parent == pointer.resolve().parent:
        atomic_write_json(pointer, {"report_dir": output_dir.name, "report_digest": report.get("report_digest")})
    return {
        "ok": bool(report.get("ok")),
        "output_dir": str(output_dir),
        "report_digest": report.get("report_digest"),
        "portability": dict(report.get("portability") or {}),
    }


def _grade_report(checkouts: Mapping[str, Any]) -> dict[str, Any]:
    pristine = checkouts.get("pristine_a") or {}
    pristine_b = checkouts.get("pristine_b") or {}
    corrupted = checkouts.get("corrupted") or {}
    watchdog_a = pristine.get("watchdog") or {}
    application_a = pristine.get("application") or {}
    synthesis_a = pristine.get("synthesis") or {}
    watchdog_b = pristine_b.get("watchdog") or {}
    application_b = pristine_b.get("application") or {}
    synthesis_b = pristine_b.get("synthesis") or {}
    watchdog_c = corrupted.get("watchdog") or {}

    regraded = {
        "pristine_ok": bool(
            watchdog_a.get("ok")
            and watchdog_a.get("healthy_count") == watchdog_a.get("goal_count")
            and application_a.get("ok")
            and application_a.get("application_score") == 1.0
            and application_a.get("unsolvable_count") == 0
            and synthesis_a.get("ok")
            and synthesis_a.get("synthesis_score") == 1.0
        ),
        "cross_checkout_determinism": bool(
            watchdog_a.get("report_digest")
            and watchdog_a.get("report_digest") == watchdog_b.get("report_digest")
            and application_a.get("application_score") == application_b.get("application_score")
            and synthesis_a.get("report_digest")
            and synthesis_a.get("report_digest") == synthesis_b.get("report_digest")
        ),
        "corruption_detected": bool(
            not watchdog_c.get("ok", True)
            and watchdog_c.get("exit_code") != 0
            and watchdog_c.get("drifted_goals") == ["routed-triage-record"]
        ),
        "goal_count": watchdog_a.get("goal_count"),
        "application_score": application_a.get("application_score"),
        "synthesis_score": synthesis_a.get("synthesis_score"),
    }
    checkouts_digest = _digest(checkouts)
    grade_digest = _digest(regraded)
    report_digest = hashlib.sha256(
        f"portability:{checkouts_digest}:{grade_digest}".encode("utf-8")
    ).hexdigest()
    return {"portability": regraded, "checkouts_digest": checkouts_digest, "grade_digest": grade_digest,
            "report_digest": report_digest,
            "ok": regraded["pristine_ok"] and regraded["cross_checkout_determinism"] and regraded["corruption_detected"]}


def verify_portability_report(report_dir: Path) -> dict[str, Any]:
    """Regrade the stored observations, including reports created before commit IDs were recorded."""
    path = durable_read_path(report_dir / "report.json")
    if not path.exists():
        return {"ok": False, "error": f"missing report.json in {report_dir}"}
    report = json.loads(path.read_bytes())
    expected = _grade_report(report.get("checkouts") or {})
    names = {"portability": "grade_recomputed_matches", "ok": "ok_matches_grade"}
    checks = {names.get(key, key): value == report.get(key) for key, value in expected.items()}
    return {"ok": all(checks.values()), "checks": checks, "report_digest": expected["report_digest"]}


def builtin_portability_plane() -> dict[str, Any]:
    """Run the three checkouts and verify their sealed results."""
    report = run_portability_plane()
    if not report["ok"]:
        return {"ok": False, "stage": "plane", "portability": report["portability"]}

    report_dir_raw = (os.environ.get("BLACKHOLE_PORTABILITY_REPORT_DIR") or "").strip()
    location = nullcontext(report_dir_raw) if report_dir_raw else tempfile.TemporaryDirectory(prefix="portability-proof-")
    with location as directory:
        out = Path(directory) if report_dir_raw else Path(directory) / "report"
        write_portability_report(report, out)
        verified = verify_portability_report(out)
        if not verified["ok"]:
            return {"ok": False, "stage": "verify", "checks": verified.get("checks")}
        result = {key: report[key] for key in ("portability", "report_digest", "used_skill_route_discovery")}
        result["ok"] = not result["used_skill_route_discovery"]
        if report_dir_raw:
            return {**result, "report_dir": str(out)}
        tampered = json.loads(durable_read_path(out / "report.json").read_text(encoding="utf-8"))
        tampered["checkouts"]["corrupted"]["watchdog"]["drifted_goals"] = []
        atomic_write_json(out / "report.json", tampered)
        if verify_portability_report(out)["ok"]:
            return {"ok": False, "stage": "tamper-falsification", "detail": "edited summary passed verification"}

        rounded = json.loads(json.dumps(report))
        rounded["portability"]["corruption_detected"] = False
        rounded["ok"] = True
        atomic_write_json(out / "report.json", rounded)
        if verify_portability_report(out)["ok"]:
            return {"ok": False, "stage": "misgrade-falsification", "detail": "rounded grade passed verification"}

    return {**result, "tamper_detected": True, "misgrade_detected": True}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capability portability proof")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true", help="run the plane and seal a report artifact")
    mode.add_argument("--export", type=Path, metavar="DIR", help="write committed source and assets into an empty directory")
    mode.add_argument("--verify", type=Path, help="verify a sealed report directory")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help="source Git repository for export or run")
    parser.add_argument("--revision", default="HEAD", help="commit, tag or branch to export or run (default: HEAD)")
    parser.add_argument("--materialize-lfs", action="store_true",
                        help="verify and export binary assets from local Git LFS storage")
    parser.add_argument("--recurse-submodules", action="store_true",
                        help="export pinned submodule source from local Git module stores")
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if (args.materialize_lfs or args.recurse_submodules) and args.verify:
        parser.error("release materialization requires --export or --run")

    try:
        release = dict(repo=args.repo, revision=args.revision, materialize_lfs=args.materialize_lfs,
                       recurse_submodules=args.recurse_submodules)
        if args.export is not None:
            summary = {"ok": True, **checkout_pristine_source(args.export, **release)}
        elif args.run:
            report = run_portability_plane(**release)
            stamp = report["run_at"].replace(":", "").replace("-", "")
            out = args.output_dir or (args.repo / DEFAULT_ARTIFACT_DIR / stamp)
            summary = write_portability_report(report, out, repo=args.repo)
        else:
            summary = verify_portability_report(args.verify)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        summary = {"ok": False, "error": str(error)}
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
