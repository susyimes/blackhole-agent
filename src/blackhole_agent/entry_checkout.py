"""Recover a pending-edit archive in a new Git worktree. Also runs as the archive's __main__."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile


def unpack_staged_blobs(root, archive, runner=subprocess.run, **options):
    if "staged.pack" in archive.namelist():
        # Git needs a file descriptor. Stage-only objects can outlive the index that owned them.
        with tempfile.TemporaryFile() as pack, archive.open("staged.pack") as source:
            shutil.copyfileobj(source, pack)
            pack.seek(0)
            runner(["git", "unpack-objects", "-r"], cwd=root, stdin=pack, capture_output=True,
                   check=True, timeout=120, **options)


def _restore_pending(destination, archive, git):
    files = json.loads(archive.read("paths.json"))
    index = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "index").rstrip(b"\r\n")))
    with archive.open("index") as source, index.open("wb") as target:
        shutil.copyfileobj(source, target)
    # Restore pending files byte-for-byte, then use the original filters for untouched paths.
    for name, member in files.items():
        path = destination / name
        if member == "directory":
            path.mkdir(parents=True, exist_ok=True)
        elif member is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, path.open("xb") as target:
                shutil.copyfileobj(source, target)
            path.chmod(stat.S_IMODE(archive.getinfo(member).external_attr >> 16))
    pending = {name.encode("utf-8") for name in files}
    tracked = git("ls-files", "-t", "--cached", "-z").split(b"\0")
    clean = b"".join(row[2:] + b"\0" for row in tracked if row.startswith(b"H ") and row[2:] not in pending)
    if clean:
        git("checkout-index", "-z", "--stdin", input=clean)


def recover_checkout(bundle: Path, destination: Path, repository: Path | None = None) -> None:
    destination = destination.parent.resolve() / destination.name
    with ZipFile(bundle) as archive:
        if bad := archive.testzip():
            raise ValueError(f"Damaged rollback archive member: {bad}")
        head = archive.read("HEAD").decode("ascii")
        conflict = "index-info" in archive.namelist()
        source = repository or (Path.cwd() if conflict else bundle.resolve().parent.parent)
        local_vars = subprocess.check_output(["git", "rev-parse", "--local-env-vars"], cwd=source).decode().splitlines()
        env = {key: value for key, value in os.environ.items() if key not in local_vars}

        def git(*args, cwd=destination, **options):
            command = ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.longpaths=true", *args]
            return subprocess.check_output(command, cwd=cwd, env=env, **options)

        common_dir = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=source)
        common = Path(os.fsdecode(common_dir.rstrip(b"\r\n")))
        if destination.resolve().is_relative_to(common):
            raise ValueError("Choose a recovery directory outside the Git database")
        # Claim a fresh directory. Even an empty existing directory belongs to its caller.
        destination.mkdir(parents=True, exist_ok=False)
        try:
            checkout = [] if conflict else ["--no-checkout"]
            git("--git-dir", str(common), "worktree", "add", "--detach", *checkout, "--",
                str(destination), head, cwd=common)
        except BaseException:
            if destination.is_dir() and not any(destination.iterdir()):
                destination.rmdir()
            raise
        try:
            unpack_staged_blobs(destination, archive, env=env)
            if conflict:
                # A linked worktree can inherit a sparse clone's exclusions. The operator needs to stage a resolution.
                if git("config", "--bool", "--default=false", "--get", "core.sparseCheckout").strip() == b"true":
                    git("sparse-checkout", "disable")
                with tempfile.TemporaryDirectory() as scratch:
                    for name, flags in (("working.patch", []), ("staged.patch", ["--cached"])):
                        if name in archive.namelist():
                            git("apply", "--whitespace=nowarn", *flags, archive.extract(name, scratch))
                git("update-index", "-z", "--index-info", input=archive.read("index-info"))
            else:
                _restore_pending(destination, archive, git)
        except BaseException:
            git("--git-dir", str(common), "worktree", "remove", "--force", "--", str(destination), cwd=common)
            raise


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit("Usage: python ARCHIVE NEW_WORKTREE [REPOSITORY]")
    recover_checkout(Path(sys.argv[0]), Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) == 3 else None)
    print(f"Recovered checkout: {Path(sys.argv[1]).resolve()}")
