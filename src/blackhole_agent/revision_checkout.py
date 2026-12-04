"""Read and measure the bytes Git would check out from a commit."""

import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO, NamedTuple


class CheckoutRemainder(NamedTuple):
    worktree: Path
    paths: tuple[bytes, ...]


class CheckoutQuote(NamedTuple):
    payload_bytes: int
    sparse: bool


class MissingCheckoutBlobs(FileNotFoundError):
    def __init__(self, paths: dict[str, str]) -> None:
        super().__init__("Git checkout blob unavailable")
        self.paths = paths


def parse_worktrees(listing: str) -> list[dict[str, str]]:
    return [dict(field.partition(" ")[::2] for field in record.split("\0"))
            for record in listing.split("\0\0") if record]


def add_mission_worktree(repo: Path, workspace: Path, branch: str, head: str, *, sparse: bool, timeout: int,
                         run: Callable[..., subprocess.CompletedProcess], recover: Callable[[], bool]) -> bool:
    """Register the pinned branch and populate it. Return whether a timeout required recovery."""
    workspace.parent.mkdir(parents=True, exist_ok=True)
    command = ["git"]
    if not sparse and run(["git", "config", "--get", "checkout.workers"], cwd=repo, check=False).returncode == 1:
        command.extend(["-c", f"checkout.workers={min(4, os.cpu_count() or 1)}"])
    command.extend(["worktree", "add"])
    if sparse:
        # Git copies the source rules during registration. Price the destination's
        # actual selection before any payload is written, even if those rules changed.
        command.append("--no-checkout")
    try:
        run([*command, "-b", branch, str(workspace), head], cwd=repo, timeout=timeout)
    except subprocess.TimeoutExpired:
        if not recover():
            raise
        recovered = True
    else:
        recovered = False
        if sparse and not recover():
            raise RuntimeError(f"Sparse checkout is incomplete or changed. Preserved at {workspace}")
    if sparse:
        # --no-checkout defers the post-checkout hook along with the payload.
        run(["git", "hook", "run", "--ignore-missing", "post-checkout", "--", "0" * len(head), head, "1"],
            cwd=workspace, timeout=timeout)
    return recovered


def resume_checkout(
    repo: Path, workspace: Path, branch: str, head: str, run_git: Callable[..., str],
    approve: Callable[[CheckoutRemainder], object],
) -> bool:
    gitfile = workspace / ".git"
    if workspace.resolve() != workspace or not gitfile.is_file() or gitfile.is_symlink():
        return False
    records = parse_worktrees(run_git("worktree", "list", "--porcelain", "-z", cwd=repo))
    record = next((row for row in records if Path(row["worktree"]) == workspace), {})
    if record.get("HEAD") != head or record.get("branch") != f"refs/heads/{branch}" or "prunable" in record:
        return False
    initializing = record.get("locked") == "initializing"
    if "locked" in record and not initializing:
        return False
    if not _restore_checkout_files(workspace, branch, head, run_git, approve):
        return False
    if initializing:
        run_git("worktree", "unlock", str(workspace), cwd=repo)
    return True


def _restore_checkout_files(
    workspace: Path, branch: str, head: str, run_git: Callable[..., str], approve: Callable[[CheckoutRemainder], object],
) -> bool:
    """Finish an interrupted checkout whose only changes are absent tracked files."""
    def git(*args: str, **kwargs) -> str:
        return run_git(*args, cwd=workspace, **kwargs)

    index = Path(git("rev-parse", "--path-format=absolute", "--git-path", "index").rstrip("\r\n"))
    lock = index.with_name("index.lock")
    if os.path.lexists(lock) or index.is_symlink():
        return False
    missing_index = not index.exists()
    status_args = ("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", "--ignore-submodules=none")
    headers = {f"# branch.oid {head}", f"# branch.head {branch}"}
    with tempfile.TemporaryDirectory(prefix="resume-", dir=index.parent) as folder:
        staged = Path(folder) / "index"
        pinned = {**os.environ, "GIT_INDEX_FILE": str(staged), "GIT_ATTR_SOURCE": head}
        live = pinned if missing_index else {**pinned, "GIT_INDEX_FILE": str(index)}
        if missing_index:
            checkout = RevisionCheckout(workspace, head, Path(folder), for_pricing=True)
            checkout.restore_sparse_index()

        def current_status():
            return git(*status_args, "--ignored=matching", env=live).split("\0")[:-1]

        status = current_status()
        if not headers.issubset(status):
            return False
        changes = [record for record in status if not record.startswith(("# ", "! "))]
        if not changes and not missing_index:
            return True
        if any(record.startswith("! ") for record in status):
            return False
        missing = []
        for record in changes:
            if not record.startswith(("1 .D N... ", "1 .D S... 160000 160000 000000 ")):
                return False
            name = record.split(" ", 8)[8].encode("utf-8", "surrogateescape")
            target = workspace / os.fsdecode(name)
            if target.parent.resolve() != target.parent or os.path.lexists(target):
                return False
            missing.append(name)
        if not missing_index:
            # Restore the priced revision even if the live index is replaced during admission.
            git("-c", "core.splitIndex=false", "read-tree", "--no-sparse-checkout", head, env=pinned)
        approve(CheckoutRemainder(workspace, tuple(missing)))
        if os.path.lexists(lock) or (missing_index and os.path.lexists(index)) or current_status() != status:
            return False
        if missing:
            git("checkout-index", "-z", "--stdin", env=pinned, input_bytes=b"\0".join(missing) + b"\0")
        if missing_index:
            # Publish without replacing an index installed by a concurrent Git process.
            if os.name == "nt":
                staged.rename(index)
            else:
                os.link(staged, index)
        final = git(*status_args).split("\0")[:-1]
        return headers.issubset(final) and all(record.startswith("# ") for record in final)


def local_object_env() -> dict[str, str]:
    """Read the named repository's local objects without replacements or lazy fetches."""
    selectors = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_ATTR_SOURCE", "GIT_NAMESPACE"}
    env = {key: value for key, value in os.environ.items() if key not in selectors}
    return dict(env, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")


def disabled_git_filters(git: Callable[..., bytes], operation: str) -> list[str]:
    """Keep Git's built-in conversions and refuse files requiring an external driver."""
    try:
        config = git("config", "--null", "--get-regexp", rf"^filter\..*\.({operation}|process)$")
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:  # No configured checkout drivers.
            return []
        raise
    settings = {}
    for entry in config.split(b"\0")[:-1]:
        key, _, value = entry.partition(b"\n")
        settings[key] = value
    drivers = {os.fsdecode(key.rsplit(b".", 1)[0]) for key, value in settings.items() if value}
    options = []
    for driver in sorted(drivers):
        if "=" in driver:
            raise ValueError("unsupported Git filter name")
        for setting in ("process=", f"{operation}=", "required=true"):
            options.extend(["-c", f"{driver}.{setting}"])
    return options


def _count_bytes(source: BinaryIO) -> int:
    size = 0
    while block := source.read(1024 * 1024):
        size += len(block)
    return size


def _output_bytes(command: list[str], repo: Path, env: dict[str, str], requests: bytes | bytearray, timeout: float) -> int:
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb") as sink, ThreadPoolExecutor(1) as pool:
        count = pool.submit(_count_bytes, source)
        try:
            subprocess.run(command, cwd=repo, env=env, input=requests, stdout=sink, stderr=subprocess.PIPE,
                           check=True, timeout=timeout)
        finally:
            sink.close()
        return count.result()


def checkout_payload_bytes(repo: Path, commit: str, *, remaining: CheckoutRemainder | None = None,
                           timeout: float | None = None) -> int:
    """Price the pending writes at a pinned commit using their destination's Git configuration."""
    return quote_checkout(repo, commit, remaining=remaining, timeout=timeout).payload_bytes


def quote_checkout(repo: Path, commit: str, *, remaining: CheckoutRemainder | None = None,
                   timeout: float | None = None) -> CheckoutQuote:
    with tempfile.TemporaryDirectory(prefix="blackhole-checkout-price-") as scratch:
        destination = remaining.worktree if remaining is not None else repo
        checkout = RevisionCheckout(destination, commit, Path(scratch), for_pricing=True, timeout=timeout)
        listing = checkout.git("ls-files", "-z", "--abbrev=64",
                               "--format=%(objectmode) %(objectname)%x09%(eolattr)%x09%(path)")
        entries = [entry.split(b"\t", 2) for entry in listing.split(b"\0")[:-1]]
        # Recovery writes explicit paths from the destination index, including any
        # paths present outside the configured sparse rules.
        wanted = (set(remaining.paths) if remaining is not None else
                  checkout.sparse_paths(entry[2] for entry in entries))
        if wanted is not None:
            entries = [entry for entry in entries if entry[2] in wanted]
            if len(entries) != len(wanted):
                raise ValueError("Checkout paths do not match the pinned Git index")
        return CheckoutQuote(_checkout_payload_bytes(checkout, entries), remaining is None and wanted is not None)


def _checkout_payload_bytes(checkout: "RevisionCheckout", entries: list[list[bytes]]) -> int:
    preserved = {name for meta, eol, name in entries if meta.startswith(b"100")
                 and eol in (b"-text", b"text eol=lf", b"text=auto eol=lf")}
    # Git resolves the text action above. --all reports only defined attributes,
    # so a literal "unspecified" encoding or filter still takes the conversion path.
    attrs = checkout.git("check-attr", "--cached", "--all", "--stdin", "-z", paths=sorted(preserved))
    fields = iter(attrs.split(b"\0")[:-1])
    for name, attr, _ in zip(fields, fields, fields, strict=True):
        if attr in (b"ident", b"working-tree-encoding", b"filter"):
            preserved.discard(name)

    # A filtered batch reports a missing blob on stdout and still exits zero.
    blobs = {meta.split()[1] for meta, _, _ in entries if not meta.startswith(b"160000 ")}
    availability = checkout.git("cat-file", "--batch-check=%(objectname) %(objectsize)", "-Z", paths=sorted(blobs))
    sizes = dict(row.split() for row in availability.split(b"\0")[:-1])
    if missing := {oid for oid, size in sizes.items() if size == b"missing"}:
        raise MissingCheckoutBlobs({os.fsdecode(name): meta.split()[1].decode("ascii") for meta, _, name in entries
                                    if not meta.startswith(b"160000 ") and meta.split()[1] in missing})
    requests = bytearray()
    size_total = regular_files = 0
    for metadata, _, name in entries:
        mode, oid = metadata.split()
        if mode == b"160000":
            continue  # Git leaves an uninitialized submodule directory.
        if mode == b"120000" or name in preserved:
            size_total += int(sizes[oid])
        elif name[:1].isspace():
            # Batch input strips leading whitespace from the path. --path preserves it verbatim.
            size_total += checkout.filtered_bytes("--path=" + os.fsdecode(name), oid.decode())
        else:
            requests.extend(oid + b" " + name + b"\0")
            regular_files += 1

    # A filtered batch header reports the unconverted blob size. Count the
    # actual byte stream, deducting exactly H NUL and a trailing NUL per file.
    if requests:
        output = checkout.filtered_bytes("--buffer", "--batch=H", "-Z", requests=requests)
        size_total += output - 3 * regular_files
    return size_total


class RevisionCheckout:
    """The caller owns the empty scratch directory and its lifetime."""

    def __init__(
        self, repo: Path, commit: str, scratch: Path, command_runner: Callable = subprocess.run,
        *, for_pricing: bool = False, timeout: float | None = None,
    ) -> None:
        scratch = scratch.absolute()
        self._runner = command_runner
        self._deadline = time.monotonic() + timeout if timeout is not None else float("inf")
        location = command_runner(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=repo, capture_output=True, check=True,
            timeout=self._timeout(120),
        )
        self._tree = scratch / "empty"
        self._tree.mkdir()
        self._env = {
            **os.environ, "GIT_DIR": os.fsdecode(location.stdout.removesuffix(b"\n")),
            "GIT_INDEX_FILE": str(scratch / "index"), "GIT_ATTR_SOURCE": commit,
        }
        if for_pricing:
            self._env.update(GIT_NO_LAZY_FETCH="1", GIT_FLUSH="0")
        self._options = [
            "git", "-c", f"core.hooksPath={scratch / 'hooks'}",
            "-c", "core.splitIndex=false", "-c", "core.fsmonitor=false",
        ]
        # A snapshot may apply Git's built-in conversions but cannot run a smudge program.
        self._options.extend(disabled_git_filters(self.git, "smudge"))
        self.git("read-tree", "--no-sparse-checkout", commit)

    def git(self, *args: str, paths: Iterable[bytes] = (), tree: Path | None = None) -> bytes:
        cwd = tree or self._tree
        return self._runner(
            [*self._options, f"--work-tree={cwd.absolute()}", *args], cwd=cwd, env=self._env,
            input=b"".join(name + b"\0" for name in paths), capture_output=True, check=True, timeout=self._timeout(120),
        ).stdout

    def _timeout(self, limit: float) -> float:
        return min(limit, max(0, self._deadline - time.monotonic()))

    def modes(self, *paths: str) -> dict[bytes, bytes]:
        modes = {}
        for entry in self.git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", *paths).split(b"\0")[:-1]:
            meta, name = entry.split(b"\t", 1)
            modes[name] = meta.split()[0]
        return modes

    def sparse_paths(self, paths: Iterable[bytes]) -> set[bytes] | None:
        if self.git("config", "--bool", "--default=false", "--get", "core.sparseCheckout").strip() != b"true":
            return None
        return set(self.git("sparse-checkout", "check-rules", "-z", paths=paths).split(b"\0")[:-1])

    def restore_sparse_index(self) -> None:
        """Rebuild skip-worktree bits in the private index without writing checkout files."""
        names = self.git("ls-files", "-z").split(b"\0")[:-1]
        selected = self.sparse_paths(names)
        if selected is not None:
            self.git("update-index", "--skip-worktree", "-z", "--stdin", paths=(n for n in names if n not in selected))

    def filtered_bytes(self, *args: str, requests: bytes | bytearray = b"") -> int:
        command = [*self._options, f"--work-tree={self._tree}", "cat-file", "--filters", *args]
        return _output_bytes(command, self._tree, self._env, requests, self._timeout(900))

    def write(self, destination: Path, paths: Iterable[bytes]) -> None:
        self.git("checkout-index", f"--prefix={destination.absolute().as_posix()}/", "-z", "--stdin", paths=paths)
