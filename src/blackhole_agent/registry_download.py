"""Resume checksum-pinned registry archives and atomically publish verified bytes."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.request import Request

from blackhole_agent.file_guard import atomic_write_json, file_guard, replace_file


def _digests(path: Path, algorithm: str) -> tuple[str, str]:
    sha256 = hashlib.sha256()
    pinned = sha256 if algorithm == "sha256" else hashlib.new(algorithm)
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            sha256.update(chunk)
            if pinned is not sha256:
                pinned.update(chunk)
    return pinned.hexdigest(), sha256.hexdigest()


def _response_extent(response: Any, offset: int, saved: dict) -> tuple[int, int | None, int | None, str]:
    """Return the starting byte, exclusive end, full length and validator."""
    headers = getattr(response, "headers", {})
    status = getattr(response, "status", None) or 200
    raw_length = headers.get("Content-Length")
    if raw_length is not None and not re.fullmatch(r"[0-9]+", raw_length):
        raise ValueError("invalid archive Content-Length")
    length = int(raw_length) if raw_length is not None else None
    etag = headers.get("ETag", "")
    if status == 200:
        return 0, length, length, etag
    if status != 206 or not offset:
        raise ValueError(f"unexpected HTTP {status} for archive download")
    span = re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", headers.get("Content-Range", ""), re.I)
    if not span:
        raise ValueError("invalid archive Content-Range")
    first, last, total = map(int, span.groups())
    if (first != offset or not first <= last < total or saved.get("total") not in (None, total)
            or length not in (None, last - first + 1)
            or (saved.get("etag") and etag and saved["etag"] != etag)):
        raise ValueError("archive range does not match the saved prefix")
    return first, last + 1, total, etag or saved.get("etag", "")


def _receive(url: str, open_url: Callable, timeout: int, body: Path, state: Path, identity: str,
             saved: dict, offset: int) -> None:
    request: str | Request = url
    if offset:
        headers = {"Range": f"bytes={offset}-"}
        if saved.get("etag"):
            headers["If-Range"] = saved["etag"]
        request = Request(url, headers=headers)
    try:
        response = open_url(request, timeout=timeout)
    except HTTPError as error:
        error.close()
        if not offset or error.code != 416:
            raise
        response = open_url(url, timeout=timeout)
        offset = 0
    with response:
        offset, limit, total, etag = _response_extent(response, offset, saved)
        strong = etag if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag) else ""
        checkpoint = {"identity": identity, "etag": strong, "total": total}
        with body.open("ab" if offset else "wb") as output:
            # Truncate an obsolete prefix before recording the identity of its replacement.
            if identity:
                atomic_write_json(state, checkpoint)
            else:
                state.unlink(missing_ok=True)
            read = getattr(response, "read1", response.read)
            while chunk := read(256 * 1024):
                if limit is not None and output.tell() + len(chunk) > limit:
                    raise ValueError("archive body exceeds its advertised byte range")
                output.write(chunk)
            if total is not None and output.tell() < total:
                raise OSError(f"incomplete archive: received {output.tell()} of {total} bytes")
        if identity and total is None:
            atomic_write_json(state, {**checkpoint, "total": body.stat().st_size})


def download_archive(url: str, dest: Path, *, algorithm: str, expected: str, open_url: Callable,
                     timeout: int, validate: Callable[[Path], None] | None = None) -> dict[str, Any]:
    """Keep at most one unpublished prefix per destination across concurrent callers and process exits."""
    scratch = dest.parent / ".partial"
    scratch.mkdir(parents=True, exist_ok=True)
    key = scratch / hashlib.sha256(os.fsencode(os.path.normcase(dest.name))).hexdigest()
    body, state = key.with_suffix(".part"), key.with_suffix(".json")
    identity = hashlib.sha256(json.dumps([url, algorithm, expected]).encode()).hexdigest() if expected else ""
    with file_guard(key, timeout=timeout):
        if expected:
            try:
                cached = _digests(dest, algorithm)
            except OSError:
                cached = None
            if cached and cached[0] == expected:
                if validate:
                    validate(dest)
                return {"sha256": cached[1], "cache_hit": True}
        try:
            saved = json.loads(state.read_bytes())
        except (FileNotFoundError, ValueError):
            saved = None
        if not identity or not isinstance(saved, dict) or saved.get("identity") != identity or not body.is_file():
            saved = {}
        offset = body.stat().st_size if saved else 0
        try:
            if not saved or offset != saved.get("total"):
                _receive(url, open_url, timeout, body, state, identity, saved, offset)
            pinned, sha256 = _digests(body, algorithm)
            if expected and pinned != expected:
                label = "shasum" if algorithm == "sha1" else algorithm
                raise ValueError(f"{label} mismatch: expected {expected}, got {pinned}")
            if validate:
                validate(body)
            replace_file(body, dest)
            return {"sha256": sha256}
        except ValueError:
            body.unlink(missing_ok=True)
            raise
        finally:
            if not expected:
                body.unlink(missing_ok=True)
            if not body.exists():
                state.unlink(missing_ok=True)
