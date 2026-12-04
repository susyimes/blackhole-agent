"""Collect signed GitHub deliveries for offline growth intake."""

import gzip
import hashlib
import json
import sqlite3
from collections.abc import Collection, Iterator
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

from blackhole_agent.session_notify import SIGNATURE_HEADER, verify_notify_signature


_EVENTS = {"issues": ("IssuesEvent", "issue"), "pull_request": ("PullRequestEvent", "pull_request")}
_MAX_BODY = 25 * 1024 * 1024
_SQLITE_HEADER = b"SQLite format 3\0"
INBOX_NAME = "github-webhooks.sqlite3"


def archive_overlaps_output(path: Path, destinations: set[Path]) -> bool:
    path = path.resolve()
    if path in destinations:
        return True
    if any(path.with_name(path.name + suffix).resolve() in destinations for suffix in ("-wal", "-shm", "-journal")):
        with path.open("rb") as stream:
            return stream.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    return False


def archive_lines(path: Path, repos: Collection[str], seen: set[str]) -> Iterator[bytes | str]:
    """Read JSON Lines, gzip, or a snapshot of unseen deliveries from a receiver."""
    if path.suffix.lower() == ".gz":
        with gzip.open(path, "rb") as stream:
            yield from stream
        return
    with path.open("rb") as stream:
        if not stream.peek(len(_SQLITE_HEADER)).startswith(_SQLITE_HEADER):
            yield from stream
            return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.create_function("unseen", 1, lambda event_id: event_id not in seen)
        db.execute("BEGIN")
        for name in repos:
            for row, in db.execute("SELECT event FROM deliveries WHERE repo=? AND unseen(id) ORDER BY id", (name,)):
                yield row


def _store_delivery(inbox: Path, repos: set[str], kind: str, delivery: str, raw: bytes) -> int:
    """Admit a verified delivery. Acknowledge only after its transaction commits."""
    try:
        event_id = "webhook:" + str(UUID(delivery))
        data = json.loads(raw.decode("utf-8"))
        repository = data["repository"]
        repo = repository["full_name"]
        if (repo.casefold() not in repos or repository.get("private") is not False
                or repository.get("visibility", "public") != "public"):
            return 403
        if kind == "ping":
            return 204
        if kind not in _EVENTS:
            return 422
        event_type, key = _EVENTS[kind]
        subject = data[key]
        action, title, url, when = data["action"], subject["title"], subject["html_url"], subject["updated_at"]
        actor = (data.get("sender") or {}).get("login", "")
        body = subject.get("body")
        if (not all(isinstance(value, str) and value.strip() for value in (action, title, url, when))
                or not isinstance(actor, str) or (body is not None and not isinstance(body, str))
                or datetime.fromisoformat(when.replace("Z", "+00:00")).tzinfo is None):
            return 400
        event = {"id": event_id, "type": event_type, "public": True, "created_at": when,
                 "repo": {"name": repo}, "actor": {"login": actor},
                 "payload": {"action": action, key: {"title": title, "html_url": url, "body": body}}}
        # The archive and Markdown publisher both require valid UTF-8 text.
        encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, AttributeError, KeyError, TypeError, RecursionError):
        return 400
    digest = hashlib.sha256(kind.encode("ascii") + b"\0")
    digest.update(raw)
    fingerprint = digest.digest()
    with closing(sqlite3.connect(inbox.resolve().as_uri() + "?mode=rw", uri=True, timeout=4)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        saved = db.execute(
            "INSERT INTO deliveries(id,repo,fingerprint,event) VALUES(?,?,?,?) ON CONFLICT(id) DO NOTHING",
            (event_id, repo, fingerprint, encoded),
        )
        if saved.rowcount:
            return 202
        original, = db.execute("SELECT fingerprint FROM deliveries WHERE id=?", (event_id,)).fetchone()
        return 200 if original == fingerprint else 409


def serve_webhooks(output: Path, repos: set[str], secret: str, port: int) -> None:
    """Serve a loopback endpoint for a forwarding HTTPS proxy."""
    if not secret or not repos:
        raise ValueError("Set GITHUB_WEBHOOK_SECRET and select at least one public repository with --repos")
    output.mkdir(parents=True, exist_ok=True)
    inbox = output / INBOX_NAME
    with closing(sqlite3.connect(inbox)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, repo TEXT NOT NULL COLLATE NOCASE,"
                   " fingerprint BLOB NOT NULL, event BLOB NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS deliveries_by_repo ON deliveries(repo, id)")

    class Receiver(BaseHTTPRequestHandler):
        timeout = 8

        def accept_delivery(self) -> int:
            if self.path != "/github":
                return 404
            if self.headers.get_content_type() != "application/json":
                return 415
            lengths = self.headers.get_all("Content-Length", [])
            if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                    or not lengths[0].isascii() or not lengths[0].isdecimal()):
                return 400
            if len(lengths[0]) > 9 or (length := int(lengths[0])) > _MAX_BODY:
                return 413
            raw = self.rfile.read(length)
            if len(raw) != length:
                return 400
            if not verify_notify_signature(secret, raw, self.headers.get(SIGNATURE_HEADER, "")):
                return 403
            return _store_delivery(inbox, repos, self.headers.get("X-GitHub-Event", ""),
                                   self.headers.get("X-GitHub-Delivery", ""), raw)

        def do_POST(self) -> None:
            try:
                status = self.accept_delivery()
            except sqlite3.Error as error:
                self.log_error("Could not store GitHub delivery: %s", error)
                status = 503
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", port), Receiver) as server:
        print(json.dumps({"url": f"http://127.0.0.1:{server.server_port}/github", "inbox": str(inbox)}), flush=True)
        server.serve_forever()
