"""Store invocation output and stream verified byte ranges from its regular files."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Iterator, NamedTuple, Sequence
from urllib.parse import parse_qs, quote

from blackhole_agent.http_preconditions import evaluate_http_preconditions

ARTIFACTS_RELATIVE = Path(".blackhole-agent") / "invocation-artifacts"
INVOCATION_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
MAX_ARTIFACT_FILES = 256
_BLOCK_BYTES = 256 * 1024


class ArtifactError(Exception):
    """Fail-closed artifact refusal with an HTTP status."""

    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status = int(status)
        self.error = str(error)
        self.payload = {"ok": False, "error": self.error}


def new_invocation_id() -> str:
    return uuid.uuid4().hex


def artifacts_root(root: Path) -> Path:
    return Path(root).resolve() / ARTIFACTS_RELATIVE


def validate_invocation_id(invocation_id: str) -> str:
    value = str(invocation_id or "")
    if value in {".", ".."} or INVOCATION_ID_PATTERN.fullmatch(value) is None:
        raise ArtifactError(400, "expected a 1-128 character invocation ID using letters, digits, dots, _ or -")
    return value


def prepare_artifact_dir(root: Path, invocation_id: str) -> Path:
    """Create the durable directory for one invocation's harvested TEMP files."""

    ident = validate_invocation_id(invocation_id)
    dest = artifacts_root(root) / ident
    dest.mkdir(parents=True, exist_ok=True)
    return dest


def _safe_relative(name: str) -> Path:
    raw = str(name or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or raw.startswith("~"):
        raise ArtifactError(400, "artifact name must be a relative file path")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise ArtifactError(400, "artifact name must not contain '..' or be empty")
    return Path(*parts)


def regular_files(folder: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Walk in path-component order without descending into links or Windows junctions."""
    pending = [folder]
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.extend(sorted(path.iterdir(), key=lambda p: (os.path.normcase(p.name), p.name), reverse=True))
            elif stat.S_ISREG(info.st_mode):
                yield path, info
        except FileNotFoundError:
            continue  # Live TEMP trees can change during a scan.


def _artifact_page(folder: Path, cursor: str | None = None) -> dict[str, Any]:
    offset = 0
    if cursor is not None:
        match = re.fullmatch(r"([1-9][0-9]{0,15})\.([0-9a-f]{64})", cursor)
        if not match:
            raise ArtifactError(400, "invalid artifact listing cursor")
        offset = int(match[1])
    digest = hashlib.sha256(os.fsencode(folder.name) + b"\0")
    rows = []
    count = 0
    for path, info in regular_files(folder):
        name = path.relative_to(folder).as_posix()
        digest.update(os.fsencode(name) + b"\0" + str(info.st_size).encode("ascii") + b"\0")
        if offset <= count < offset + MAX_ARTIFACT_FILES:
            rows.append({"name": name, "bytes": info.st_size})
        count += 1
    version = digest.hexdigest()
    if cursor is not None:
        if cursor.partition(".")[2] != version:
            raise ArtifactError(409, "artifact listing changed; restart at the first page")
        if offset >= count or offset % MAX_ARTIFACT_FILES:
            raise ArtifactError(400, "invalid artifact listing offset")
    page = {"ok": True, "invocation_id": folder.name, "files": rows}
    if offset + len(rows) < count:
        page["next"] = f"/artifacts/{folder.name}?cursor={offset + len(rows)}.{version}"
    return page


def list_artifact_files(dest: Path) -> list[dict[str, Any]]:
    """Return the first page of regular files for callers that only need a preview."""
    return _artifact_page(Path(dest))["files"]


def _artifact_folder(root: Path, invocation_id: str) -> Path:
    ident = validate_invocation_id(invocation_id)
    folder = artifacts_root(root).resolve() / ident
    if not folder.is_dir() or folder.resolve() != folder:
        raise ArtifactError(404, f"unknown invocation artifacts: {ident}")
    return folder


def list_invocation_artifacts(root: Path, invocation_id: str, *, cursor: str | None = None) -> dict[str, Any]:
    folder = _artifact_folder(root, invocation_id)
    try:
        return _artifact_page(folder, cursor)
    except OSError as exc:
        raise ArtifactError(409, "artifact inventory unavailable") from exc


def _artifact_path(root: Path, invocation_id: str, name: str) -> Path:
    folder = _artifact_folder(root, invocation_id)
    relative = _safe_relative(name)
    target = (folder / relative).resolve()
    if not target.is_relative_to(folder):
        raise ArtifactError(400, "artifact name escapes the invocation directory")
    if not target.is_file() or target != folder / relative:
        raise ArtifactError(404, f"unknown artifact: {relative.as_posix()}")
    return target


class ArtifactResponse(NamedTuple):
    status: int
    content_type: str
    length: int | None
    headers: dict[str, str]
    chunks: Iterable[bytes]


def _fingerprint(source: BinaryIO, size: int) -> list[bytes]:
    """One digest per block lets a later read verify every byte before sending it."""
    checksums = []
    for offset in range(0, size, _BLOCK_BYTES):
        count = min(_BLOCK_BYTES, size - offset)
        block = source.read(count)
        if len(block) != count:
            raise ArtifactError(409, "artifact changed while opening the download")
        checksums.append(hashlib.sha256(block).digest())
    return checksums


def _verified_slice(source: BinaryIO, checksums: list[bytes], size: int, start: int, stop: int) -> Iterator[bytes]:
    offset = start - start % _BLOCK_BYTES
    source.seek(offset)
    while offset < stop:
        block = source.read(min(_BLOCK_BYTES, size - offset))
        if hashlib.sha256(block).digest() != checksums[offset // _BLOCK_BYTES]:
            raise OSError("artifact changed during transfer")
        yield block[max(start - offset, 0):stop - offset]
        offset += len(block)


def _multipart_response(
    ranges: Sequence[Sequence[int]], size: int, content_type: str, headers: dict[str, str],
    read: Callable[[int, int], Iterator[bytes]],
) -> ArtifactResponse | None:
    boundary = uuid.uuid4().hex
    closing = f"--{boundary}--\r\n".encode("ascii")
    parts = [
        (start, last + 1, f"--{boundary}\r\nContent-Type: {content_type}\r\n"
                         f"Content-Range: bytes {start}-{last}/{size}\r\n\r\n".encode("ascii"))
        for start, last in ranges
    ]
    length = len(closing) + sum(len(prefix) + stop - start + 2 for start, stop, prefix in parts)
    if length >= size:
        return None

    def chunks() -> Iterator[bytes]:
        for start, stop, prefix in parts:
            yield prefix
            yield from read(start, stop)
            yield b"\r\n"
        yield closing

    return ArtifactResponse(206, f"multipart/byteranges; boundary={boundary}", length, headers, chunks())


@contextmanager
def open_artifact_response(
    root: Path, invocation_id: str, name: str = "", fields: Sequence[tuple[str, str]] = (),
    *, query: str = "",
) -> Iterator[ArtifactResponse]:
    """Open a listing or file GET. The caller consumes chunks inside the context."""
    if not str(name or "").strip():
        cursors = parse_qs(query, keep_blank_values=True).get("cursor", [])
        if len(cursors) > 1:
            raise ArtifactError(400, "expected one artifact listing cursor")
        payload = list_invocation_artifacts(root, invocation_id, cursor=cursors[0] if cursors else None)
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        yield ArtifactResponse(200, "application/json", len(body), {}, (body,))
        return

    path = _artifact_path(root, invocation_id, name)
    try:
        source = path.open("rb")
    except OSError as exc:
        raise ArtifactError(404, f"cannot open artifact: {name}") from exc
    with source:
        try:
            size = os.fstat(source.fileno()).st_size
            checksums = _fingerprint(source, size)
        except OSError as exc:
            raise ArtifactError(409, "artifact unavailable during download") from exc
        etag = '"' + hashlib.sha256(b"".join(checksums)).hexdigest() + '"'
        decision = evaluate_http_preconditions("GET", fields, etag=etag, length=size)
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        filename = quote(path.name, safe="")
        disposition = f'filename="{filename}"' if filename == path.name else f"filename*=UTF-8''{filename}"
        headers = {"Accept-Ranges": "bytes", "ETag": etag, "Content-Disposition": f"attachment; {disposition}"}
        status = decision["status"]
        if decision["content_range"]:
            headers["Content-Range"] = decision["content_range"]
        if status in (304, 412, 416):
            yield ArtifactResponse(status, content_type, None if status == 304 else 0, headers, ())
            return

        def read(start: int, stop: int) -> Iterator[bytes]:
            return _verified_slice(source, checksums, size, start, stop)

        ranges = decision["ranges"]
        if len(ranges) == 1:
            start, last = ranges[0]
            yield ArtifactResponse(206, content_type, last - start + 1, headers, read(start, last + 1))
        elif ranges and (multipart := _multipart_response(ranges, size, content_type, headers, read)):
            yield multipart
        else:
            yield ArtifactResponse(200, content_type, size, headers, read(0, size))


def serve_invocation_artifact(root: Path, invocation_id: str, name: str = "") -> tuple[int, str, bytes, dict[str, str]]:
    """Materialize a response for in-process callers that need its bytes."""
    with open_artifact_response(root, invocation_id, name) as response:
        return response.status, response.content_type, b"".join(response.chunks), response.headers


def read_invocation_artifact(root: Path, invocation_id: str, name: str) -> tuple[bytes, str, str]:
    relative = _safe_relative(name)
    _, content_type, body, _ = serve_invocation_artifact(root, invocation_id, relative.as_posix())
    return body, content_type, relative.name
