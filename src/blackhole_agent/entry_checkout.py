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


def recover_checkout(bundle: Path, destination: Path) -> None:
    common = bundle.resolve().parent.parent
    destination = destination.parent.resolve() / destination.name
    if destination.resolve().is_relative_to(common):
        raise ValueError("Choose a recovery directory outside the Git database")
    local_vars = subprocess.check_output(["git", "rev-parse", "--local-env-vars"], cwd=common).decode().splitlines()
    env = {key: value for key, value in os.environ.items() if key not in local_vars}

    def git(*args, cwd=destination, **options):
        return subprocess.check_output(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=cwd, env=env, **options)

    with ZipFile(bundle) as archive:
        if bad := archive.testzip():
            raise ValueError(f"Damaged rollback archive member: {bad}")
        head = archive.read("HEAD").decode("ascii")
        files = json.loads(archive.read("paths.json"))
        # Claim a fresh directory. Even an empty existing directory belongs to its caller.
        destination.mkdir(parents=True, exist_ok=False)
        try:
            git("--git-dir", str(common), "worktree", "add", "--detach", "--no-checkout", "--",
                str(destination), head, cwd=common)
        except BaseException:
            if destination.is_dir() and not any(destination.iterdir()):
                destination.rmdir()
            raise
        try:
            unpack_staged_blobs(destination, archive, env=env)
            index = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "index").rstrip(b"\r\n")))
            with archive.open("index") as source, index.open("wb") as target:
                shutil.copyfileobj(source, target)
            # Materialize pending files byte-for-byte, including edited checkout attributes.
            # The copied index supplies only the untouched paths, using ordinary Git filters.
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
        except BaseException:
            git("--git-dir", str(common), "worktree", "remove", "--force", "--", str(destination), cwd=common)
            raise


if __name__ == "__main__":
    recover_checkout(Path(sys.argv[0]), Path(sys.argv[1]))
    print(f"Recovered checkout: {Path(sys.argv[1]).resolve()}")
