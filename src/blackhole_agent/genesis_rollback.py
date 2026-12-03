"""Keep the Git entry point of a selection turn across kernel and controller retries."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from blackhole_agent import entry_checkout
from blackhole_agent.file_guard import atomic_write_json, replace_file
from blackhole_agent.milestone_commit import git_index_path, run_git_pathspec

PRIVATE_RECOVERY_NAMES = frozenset({".env", ".env.local", "credentials.json", "id_rsa", "id_rsa.pub"})
PRIVATE_RECOVERY_SUFFIXES = (".pem", ".key")


def _skip_reason(root: Path, name: str) -> str:
    path = Path(name)
    if path.anchor or ".." in path.parts or not path.parts or ".git" in (part.lower() for part in path.parts):
        return "outside_workspace"
    if path.name.lower() in PRIVATE_RECOVERY_NAMES or path.suffix.lower() in PRIVATE_RECOVERY_SUFFIXES:
        return "protected_name"
    raw = root
    for part in path.parts:
        raw = raw / part
        try:
            info = raw.lstat()
        except (FileNotFoundError, NotADirectoryError):
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return "reparse"
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            return "special_file"
    return ""


def _entry_status(root: Path, runner: Callable, state_dir: Path | None) -> list[tuple[str, str]]:
    from blackhole_agent.unbound import _porcelain_entries

    rows = _porcelain_entries(root, command_runner=runner)
    if state_dir is not None and root in state_dir.parents:
        return [(code, name) for code, name in rows if not (root / name).is_relative_to(state_dir)]
    return rows


def file_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info.st_ino, info.st_size, info.st_mode, info.st_mtime_ns, info.st_ctime_ns


def pack_index_blobs(root: Path, tmp: Path, archive: ZipFile, entries: bytes, *,
                     names: set[bytes] | None = None, runner: Callable = subprocess.run) -> None:
    """Keep exactly the selected index blobs, including versions unreachable from a commit."""
    objects = set()
    for row in entries.split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        mode, oid, _ = meta.split()
        if mode != b"160000" and (names is None or name in names):
            objects.add(oid)
    if objects:
        pack = tmp / "staged.pack"
        with pack.open("wb") as output:
            runner(["git", "pack-objects", "--stdout"], cwd=root, input=b"\n".join(sorted(objects)) + b"\n",
                   stdout=output, stderr=subprocess.PIPE, check=True, timeout=120)
        archive.write(pack, "staged.pack", compress_type=ZIP_STORED)


def save_pending_edits(root: Path, destination: Path, runner: Callable, state_dir: Path | None = None,
                       *, recovery_head: str = "") -> bool:
    """Save the real index and raw pending files off-branch, before the kernel can change either."""
    from blackhole_agent.unbound import run_command

    entries = _entry_status(root, runner, state_dir)
    if not entries:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        tmp = Path(scratch)
        index = tmp / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        real_index = git_index_path(root, runner)
        stamps = {real_index: file_stamp(real_index)}
        if real_index.exists():
            shutil.copyfile(real_index, index)
            run_command(["git", "update-index", "--no-split-index", "--no-fsmonitor", "--no-untracked-cache"],
                        cwd=root, env=env, command_runner=runner)
        else:
            run_command(["git", "read-tree", "--empty"], cwd=root, env=env, command_runner=runner)
        files = {}
        bundle = tmp / "edits.zip"
        with ZipFile(bundle, "w", compression=ZIP_DEFLATED, strict_timestamps=False) as archive:
            archive.write(index, "index")
            for name in dict.fromkeys(name for _, name in entries):
                raw = root / name
                reason = _skip_reason(root, name)
                if recovery_head and (reason or (raw / ".git").exists() or name.endswith("/")):
                    raise RuntimeError(f"Cannot checkpoint pending path {name!r}: {reason or 'nested repository'}")
                if reason:
                    continue
                stamps[raw] = file_stamp(raw)
                if raw.is_file():
                    member = f"work/{len(files)}"
                    archive.write(raw, member)
                    files[name] = member
                else:
                    files[name] = "directory" if raw.is_dir() else None
            staged = {name.encode("utf-8") for code, name in entries if code[0] not in " ?"}
            if staged:
                rows = runner(["git", "ls-files", "--stage", "-z"], cwd=root, env=env,
                              capture_output=True, check=True, timeout=120).stdout
                entries_bytes = rows.encode("utf-8") if isinstance(rows, str) else rows
                pack_index_blobs(root, tmp, archive, entries_bytes, names=staged, runner=runner)
            archive.writestr("paths.json", json.dumps(files))
            if recovery_head:
                archive.write(entry_checkout.__file__, "__main__.py")
                archive.writestr("HEAD", recovery_head)
        if any(file_stamp(path) != stamp for path, stamp in stamps.items()) or _entry_status(root, runner, state_dir) != entries:
            raise RuntimeError("Checkout changed while saving pending edits. Retry the selection turn.")
        bundle.chmod(0o600)
        replace_file(bundle, destination)
    return True


def _install_member(archive: ZipFile, member: str, path: Path) -> None:
    """Finish copying before replacing the destination."""
    output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output, archive.open(member) as source:
            shutil.copyfileobj(source, output)
        temporary.chmod(stat.S_IMODE(archive.getinfo(member).external_attr >> 16))
        replace_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _restore_index(root: Path, archive: ZipFile, runner: Callable) -> None:
    entry_checkout.unpack_staged_blobs(root, archive, runner)
    index = git_index_path(root, runner)
    lock = index.with_name(index.name + ".lock")
    key = hashlib.sha256(os.fsencode(archive.filename)).hexdigest()
    prepared = index.with_name(f"blackhole-{key}.index")
    token = f"blackhole-entry-index {key}".encode("ascii")
    if not lock.exists():
        _install_member(archive, "index", prepared)
        try:
            os.link(prepared, lock)
        except FileExistsError as exc:
            raise RuntimeError(f"Git index is locked: {lock}") from exc
        except OSError:
            # Filesystems without hard links can identify an interrupted restore by its token.
            with lock.open("xb") as owner:
                owner.write(token)
    lock_info = lock.lstat()
    if not stat.S_ISREG(lock_info.st_mode):
        raise RuntimeError(f"Git index is locked: {lock}")
    if prepared.exists() and lock.samefile(prepared):
        replace_file(lock, index)
        prepared.unlink()
    else:
        if lock_info.st_size != len(token):
            raise RuntimeError(f"Git index is locked: {lock}")
        with lock.open("rb") as owner:
            if owner.read(len(token) + 1) != token:
                raise RuntimeError(f"Git index is locked: {lock}")
        if not prepared.exists():
            _install_member(archive, "index", prepared)
        replace_file(prepared, index)
        lock.unlink()


def _remove_empty_directory(root: Path, path: Path) -> bool:
    """A retired file may now be a directory. Remove only its empty, ordinary directories."""
    for child in path.iterdir():
        if _skip_reason(root, str(child.relative_to(root))) or not child.is_dir():
            return False
        if not _remove_empty_directory(root, child):
            return False
    path.rmdir()
    return True


def restore_unaccepted_workspace(workspace: Path, *, command_runner: Callable[..., Any] = subprocess.run,
                                 archive: ZipFile | None = None, state_dir: Path | None = None) -> dict:
    """Restore the entry index, then its working files, applying ignore rules before removing loose files."""
    from blackhole_agent.unbound import run_command

    root = workspace.resolve()
    files = json.loads(archive.read("paths.json")) if archive else {}
    if archive:
        _restore_index(root, archive, command_runner)
    else:
        run_command(["git", "read-tree", "--reset", "HEAD"], cwd=root, command_runner=command_runner)
    restored, removed, skipped = [], [], []

    def pending():
        # Index-only changes belong to the entry. Untracked files have no index source.
        entries = _entry_status(root, command_runner, state_dir)
        actions = {p: ("remove" if code == "??" else "index") for code, p in entries if code[1] != " "}
        actions.update(files)
        return actions

    def apply(rows):
        writes = {}
        for name, source in rows.items():
            path = root / name
            if reason := _skip_reason(root, name):
                skipped.append({"path": name, "reason": reason})
            elif source == "remove":
                if path.is_file():
                    path.unlink()
                    removed.append(name)
                elif path.is_dir():
                    skipped.append({"path": name, "reason": "not_a_file"})
            else:
                writes[name] = source
        indexed = []
        for name, source in sorted(writes.items(), key=lambda entry: len(Path(entry[0]).parts)):
            path = root / name
            if source == "directory":
                if path.is_file():
                    path.unlink()
                path.mkdir(parents=True, exist_ok=True)
            elif path.is_dir() and not _remove_empty_directory(root, path):
                skipped.append({"path": name, "reason": "directory_in_the_way"})
                continue
            elif source is None:
                if path.is_file():
                    path.unlink()
                    removed.append(name)
                continue
            elif source == "index":
                indexed.append(name)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _install_member(archive, source, path)
            restored.append(name)
        if indexed:
            run_git_pathspec(root, ["restore", "--worktree", "--no-recurse-submodules"], indexed, command_runner=command_runner)

    applied = set()
    rows = pending()
    while rules := {p for p in rows.keys() - applied if Path(p).name.lower() in {".gitignore", ".gitattributes"}}:
        depth = min(p.count("/") for p in rules)
        level = {p: rows[p] for p in rules if p.count("/") == depth}
        for rule in list(level):
            for parent in Path(rule).parents:
                name = parent.as_posix()
                if rows.get(name) in {"remove", "directory"}:
                    level[name] = rows[name]
        apply(level)
        if any(item["path"] in level for item in skipped):
            raise RuntimeError("Cannot restore checkout rules before cleaning rejected files")
        applied.update(level)
        rows = pending()
    apply({p: source for p, source in rows.items() if p not in applied})
    status = _entry_status(root, command_runner, state_dir)
    unrestored = {item["path"] for item in skipped}
    if blocked := unrestored.intersection(files):
        raise RuntimeError(f"Rollback pending at {min(blocked)}")
    unrestored.update(name for _, name in status if name not in files)
    return {"restored_tracked": restored, "removed_untracked": removed, "skipped": skipped,
            "clean": not status, "unrestored": sorted(unrestored)}


class GenesisRollback:
    def __init__(self, workspace: Path, turn_dir: Path, command_runner: Callable[..., Any]):
        self.workspace = workspace.resolve()
        turn = turn_dir.resolve()
        self.path = turn / "selection-checkpoint.json"
        self.state_dir = turn.parent.parent if turn.parent.name == "turns" else turn
        if self.state_dir == self.workspace:
            self.state_dir = turn.parent
        self.runner = command_runner
        self.point: dict[str, str] = {}

    def git(self, *args: str, **options: Any) -> subprocess.CompletedProcess:
        from blackhole_agent.unbound import run_command

        return run_command(["git", *args], cwd=self.workspace, command_runner=self.runner, **options)

    def checkout_ref(self) -> str:
        result = self.git("symbolic-ref", "--quiet", "HEAD", check=False)
        if result.returncode == 1:
            return "HEAD"  # A detached checkout has its own direct ref.
        if result.returncode:
            raise RuntimeError(f"Cannot identify selection checkout: {result.stderr}")
        return result.stdout.strip()

    def begin(self, prior_turn: dict | None) -> None:
        ref = self.checkout_ref()
        if not self.path.exists():
            head = self.git("rev-parse", "--verify", ref).stdout.strip()
            self.point = {"entry_ref": ref, "entry_head": head}
            gate = prior_turn.get("selection_gate") if isinstance(prior_turn, dict) else None
            if isinstance(gate, dict) and gate.get("accepted") is False:
                receipt = prior_turn.get("rejected_workspace_restore") or {}
                expected = receipt.get("entry_ref", ref)
                if ref != expected:
                    raise RuntimeError(f"Selection cleanup requires checkout {expected}, found {ref}")
                if receipt.get("entry_head", head) == head:
                    if receipt.get("edits_turn"):
                        self.point["edits_turn"] = receipt["edits_turn"]
                    self.restore_files()
            if "edits_turn" not in self.point:
                turn = self.path.parent.name
                if save_pending_edits(self.workspace, self.edits_path(turn), self.runner, self.state_dir):
                    self.point["edits_turn"] = turn
            atomic_write_json(self.path, self.point)
            return
        self.point = json.loads(self.path.read_bytes())
        self.require_checkout(ref)
        if "rejected_head" in self.point:
            receipt = self.restore()
            if ref := receipt["recovery_ref"]:
                archive = self.path.with_name(f"rejected-{self.point['rejected_head']}.json")
                atomic_write_json(archive, {**self.point, "recovery_ref": ref})
            del self.point["rejected_head"]
            atomic_write_json(self.path, self.point)

    def require_checkout(self, ref: str) -> None:
        if self.point["entry_ref"] != ref:
            raise RuntimeError(f"Selection rollback requires checkout {self.point['entry_ref']}, found {ref}")

    def record_rejection(self) -> None:
        ref = self.point["entry_ref"]
        # An attached branch can still be identified if the kernel switched away.
        self.point["rejected_head"] = (
            self.git("rev-parse", "--verify", ref).stdout.strip()
            if ref != "HEAD" or self.checkout_ref() == ref else self.point["entry_head"]
        )
        atomic_write_json(self.path, self.point)

    def edits_path(self, turn: str) -> Path:
        if Path(turn).name != turn or turn in {"", ".", ".."}:
            raise ValueError("Invalid selection checkpoint directory")
        path = self.path.parent.parent / turn / "entry-edits.zip"
        if path.is_relative_to(self.workspace):
            # A co-located mission must never stage its own backup with git add -A.
            key = hashlib.sha256(os.fsencode(path)).hexdigest()
            return Path(self.git("rev-parse", "--path-format=absolute", "--git-path",
                                 f"blackhole-entry-edits/{key}.zip").stdout.strip())
        return path

    def restore_files(self) -> dict:
        turn = self.point.get("edits_turn")
        source = ZipFile(self.edits_path(turn)) if turn else nullcontext(None)
        with source as archive:
            if archive and archive.testzip() is not None:
                raise ValueError("Damaged selection checkpoint")
            return restore_unaccepted_workspace(self.workspace, command_runner=self.runner, archive=archive,
                                                state_dir=self.state_dir)

    def restore(self) -> dict[str, Any]:
        self.require_checkout(self.checkout_ref())
        ref, entry, tip = (self.point[key] for key in ("entry_ref", "entry_head", "rejected_head"))
        if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in (entry, tip)):
            raise ValueError("Invalid commit in selection checkpoint")
        current = self.git("rev-parse", "--verify", ref).stdout.strip()
        if current not in {tip, entry}:
            raise RuntimeError(f"Selection rollback stopped because {ref} moved to {current}")
        recovery_ref = ""
        if tip != entry:
            recovery_ref = f"refs/blackhole-agent/rejected/{tip}"
            exists = self.git("show-ref", "--verify", "--quiet", recovery_ref, check=False)
            operation = "create" if exists.returncode == 1 else "verify"
            # Keep the rejected chain and compare-and-swap its original branch together.
            # A retry after the ref transaction verifies the same saved tip and entry.
            commands = f"{operation} {recovery_ref}\0{tip}\0update {ref}\0{entry}\0{current}\0"
            self.git("update-ref", "--no-deref", "-m", "isolate rejected genesis", "--stdin", "-z",
                     input_bytes=commands.encode("utf-8"))
            self.require_checkout(self.checkout_ref())
        result = self.restore_files()
        if recovery_ref and result["unrestored"]:
            changed = self.git("diff", "--no-renames", "--name-only", "-z", entry, tip, exact_stdout=True)
            conflicts = set(changed.stdout.split("\0")).intersection(result["unrestored"])
            if conflicts:
                raise RuntimeError(f"Rollback pending at {min(conflicts)}. Recover commits at {recovery_ref}")
        return {**result, **self.point, "recovery_ref": recovery_ref}
