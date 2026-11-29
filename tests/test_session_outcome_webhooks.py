"""Session callback validation, signatures, restart recovery and delivery accounting."""

import json
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

from blackhole_agent.capability_service import build_server
from blackhole_agent.capability_sessions import SessionManager, sessions_dir
from blackhole_agent.session_notify import (
    NotifyTargetError, normalize_notify_spec, retry_after_deadline, validate_notify_url, verify_notify_signature,
)
from tests.acceptance.test_session_outcome_webhooks import (
    EXPECTED, SECRET, create, receiver, request, serving, wait_session, write_tool,
)
from tests.acceptance.test_terminal_callback_recovery import service


@pytest.fixture
def plane(tmp_path):
    root = tmp_path / "repo"
    write_tool(root)
    with serving(build_server(root, port=0)) as base:
        yield base


def test_loopback_url_accepted_and_non_loopback_refused():
    loopback = "http://127.0.0.1:9/hooks"
    assert validate_notify_url(loopback) == loopback
    for url in ("http://8.8.8.8/hooks", "http://169.254.169.254/latest/meta-data/", "file:///etc/passwd"):
        with pytest.raises(NotifyTargetError):
            validate_notify_url(url)
    for pair in ((loopback, None), (None, SECRET)):
        with pytest.raises(NotifyTargetError):
            normalize_notify_spec(*pair)


def test_terminal_session_posts_signed_callback(plane, tmp_path):
    acknowledge = threading.Event()
    with receiver(acknowledge=acknowledge) as (url, items):
        status, body = create(plane, url)
        session = body["session"]
        assert status == 200 and session["notify_secret_present"] is True and "notify_secret" not in session
        sid = session["session_id"]
        final = wait_session(plane, sid)
        assert final["status"] == "solved" and final["outcome"] == EXPECTED and "notify_secret" not in final
        [(raw, signature)] = items(1)
        # A second sender recovers while the first POST is still unacknowledged.
        other = SessionManager(tmp_path / "repo")
        try:
            other.recover()
            assert len(items(2, timeout=0.4)) == 1
        finally:
            acknowledge.set()
            other.outbox.close()
        payload = json.loads(raw)
        assert payload["event"] == "session.terminal" and payload["session_id"] == sid
        assert payload["status"] == "solved" and payload["outcome"] == EXPECTED
        assert payload["session_digest"] == final["session_digest"]
        assert verify_notify_signature(SECRET, raw, signature)
        assert not verify_notify_signature("wrong-secret-value", raw, signature)
        receipt = wait_session(plane, sid, delivered=True)["notify"]
        assert receipt["delivered"] is True and receipt["attempts"] == 1


def test_503_then_200_retries_and_marks_delivered(plane):
    with receiver(fail_first=True) as (url, items):
        status, body = create(plane, url)
        final = wait_session(plane, body["session"]["session_id"], delivered=True)
        assert status == 200 and final["status"] == "solved" and final["notify"]["delivered"]
        assert len(items()) == 2


def test_session_without_notify_does_not_post(plane):
    with receiver() as (_, items):
        status, body = create(plane)
        assert status == 200 and not body["session"].get("notify_url")
        assert wait_session(plane, body["session"]["session_id"])["status"] == "solved"
        assert items(1, timeout=0.4) == []


def test_non_loopback_notify_url_refused_before_tools(plane):
    status, error = create(plane, "http://8.8.8.8/hooks/session")
    assert status == 422 and error["ok"] is False
    code, listing = request("GET", plane + "/sessions")
    assert code == 200 and listing["count"] == 0


def test_retry_deadline_forms():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = now + timedelta(seconds=5)
    for value in ("5", "0005", format_datetime(end, usegmt=True), end.strftime("%a %b %d %H:%M:%S %Y")):
        assert retry_after_deadline(value, now) == end
    for value in ("bad header", "-1", "0.5", ""):
        assert retry_after_deadline(value, now) is None
    assert retry_after_deadline("9" * 100, now) == datetime.max.replace(tzinfo=timezone.utc)


def legacy_sessions(root, url, receipts):
    write_tool(root)
    with serving(build_server(root, port=0)) as base:
        records = [wait_session(base, create(base)[1]["session"]["session_id"]) for _ in receipts]
    for record, (attempts, status) in zip(records, receipts):
        record.update(notify_url=url, notify_secret=SECRET,
                      notify={"attempts": attempts, "delivered": False, "last_status": status})
        path = sessions_dir(root) / (record["session_id"] + ".json")
        path.write_text(json.dumps(record), encoding="utf-8")
    return [record["session_id"] for record in records]


def test_recover_legacy_receipts(tmp_path: Path):
    root = tmp_path / "repo"
    with receiver() as (url, items):
        pending, _, _ = legacy_sessions(root, url, [(2, 503), (1, 410), (4, 503)])
        with serving(build_server(root, port=0)) as base:
            receipt = wait_session(base, pending, delivered=True)["notify"]
            assert receipt["delivered"] and receipt["attempts"] == 3
            assert [json.loads(raw)["session_id"] for raw, _ in items(2, timeout=0.5)] == [pending]


def test_worker_dies_before_last_acknowledgment(tmp_path):
    acknowledge = threading.Event()
    with receiver(acknowledge=acknowledge) as (url, items):
        sid, = legacy_sessions(tmp_path, url, [(3, 503)])
        with service(tmp_path):
            assert len(items(1)) == 1
        acknowledge.set()
        with service(tmp_path) as base:
            receipt = wait_session(base, sid)["notify"]
            assert len(items(2, timeout=0.6)) == 1
            assert receipt["attempts"] == 4 and not receipt["delivered"]
            assert receipt["last_status"] is None and receipt["last_error"] == "response_unconfirmed"
