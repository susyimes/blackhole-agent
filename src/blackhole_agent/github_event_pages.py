"""Private, revalidated GitHub event pages. Writers hold the intake cursor lock."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from blackhole_agent.file_guard import atomic_write_text


_BYTE_BUDGET = 32 * 1024 * 1024
_PAGE_LIMIT = 512
_ENTITY_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"')


class UnmatchedEventPage(RuntimeError):
    """A retry needs an unconditional read of this page."""


def discard_partial_page_writes(directory: Path) -> None:
    for draft in directory.glob(".*.json-*.tmp"):
        if re.fullmatch(r"\.[0-9a-f]{64}\.json-[0-9a-f]{32}\.tmp", draft.name):
            draft.unlink(missing_ok=True)


@dataclass
class EventPage:
    path: Path
    etag: str = ""
    link: str = ""
    events: list[dict[str, Any]] | None = None

    @classmethod
    def load(cls, directory: Path, request: requests.PreparedRequest) -> EventPage:
        # Include negotiated headers, cookies and authorization in the fingerprint.
        # The underlying credentials never become part of the persisted key.
        headers = {key.lower(): value.decode("latin-1") if isinstance(value, bytes) else value
                   for key, value in request.headers.items()}
        scope = json.dumps([request.url, headers], sort_keys=True).encode()
        path = directory / (hashlib.sha256(scope).hexdigest() + ".json")
        try:
            tag, link, events = json.loads(path.read_bytes())
            if isinstance(tag, str) and _ENTITY_TAG.fullmatch(tag) and isinstance(link, str) and isinstance(events, list):
                return cls(path, tag, link, events)
        except (FileNotFoundError, ValueError, TypeError):
            pass
        return cls(path)

    def decode(self, response: requests.Response) -> Any:
        etag = response.headers.get("ETag", self.etag if response.status_code == 304 else "")
        if response.status_code == 304:
            if (self.events is None or response.request.headers.get("If-None-Match") != self.etag
                    or etag.removeprefix("W/") != self.etag.removeprefix("W/")):
                self.path.unlink(missing_ok=True)
                raise UnmatchedEventPage("GitHub returned 304 without a matching saved event page")
            events = self.events
            if self.link:
                response.headers.setdefault("Link", self.link)
        else:
            events = response.json()
        link = response.headers.get("Link", "")
        cacheable = (
            response.status_code in {200, 304} and _ENTITY_TAG.fullmatch(etag) and isinstance(events, list)
            and "no-store" not in response.headers.get("Cache-Control", "").lower()
            and "*" not in {field.strip() for field in response.headers.get("Vary", "").split(",")}
        )
        if not cacheable:
            self.path.unlink(missing_ok=True)
        elif (etag, link, events) != (self.etag, self.link, self.events):
            self._store(json.dumps([etag, link, events], ensure_ascii=True, separators=(",", ":")))
        return events

    def _store(self, data: str) -> None:
        # The compact ASCII encoding makes its character count equal to the stored bytes.
        room = _BYTE_BUDGET - len(data)
        if room < 0:
            self.path.unlink(missing_ok=True)
            return
        files = [(p.stat(), p) for p in self.path.parent.glob("*.json")
                 if p != self.path and re.fullmatch("[0-9a-f]{64}", p.stem)]
        files.sort(key=lambda row: row[0].st_mtime_ns, reverse=True)
        for count, (stat, path) in enumerate(files, start=2):
            room -= stat.st_size
            if room < 0 or count > _PAGE_LIMIT:
                path.unlink()
        atomic_write_text(self.path, data)


def get_event_page(
    session: requests.Session, url: str, params: dict | None, headers: dict[str, str], timeout: int, directory: Path,
) -> tuple[requests.Response, EventPage | None]:
    request = session.prepare_request(requests.Request("GET", url, params=params, headers=headers))
    options = session.merge_environment_settings(request.url, {}, True, None, None)
    page = None
    conditional = any(name in request.headers for name in ("Range", "If-None-Match", "If-Modified-Since"))
    if not (options["cert"] or conditional or "no-store" in request.headers.get("Cache-Control", "").lower()):
        page = EventPage.load(directory, request)
        if page.etag:
            request.headers["If-None-Match"] = page.etag
    # A validator belongs to the selected URL. Let Requests follow a redirect
    # without that validator if a formerly direct resource has moved.
    response = session.send(request, timeout=timeout, allow_redirects=not (page and page.etag), **options)
    if page and page.etag and (redirect := response.next) is not None:
        response.close()
        redirect.headers.pop("If-None-Match", None)
        options = session.merge_environment_settings(redirect.url, {}, True, None, None)
        return session.send(redirect, timeout=timeout, **options), None
    return response, None if response.history else page
