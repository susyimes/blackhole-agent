"""Send signed terminal outcomes to loopback receivers and read their retry deadlines."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import socket
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlparse

from blackhole_agent.http_preconditions import parse_http_date

SIGNATURE_HEADER = "X-Hub-Signature-256"
NOTIFY_EVENT = "session.terminal"
NOTIFY_USER_AGENT = "blackhole-session-notify/1"
MIN_SECRET_CHARS = 8
MAX_SECRET_CHARS = 128
ALLOWED_SCHEMES = frozenset({"http", "https"})
RETRY_DELAYS_SECONDS = (0.05, 0.15, 0.4)
MAX_NOTIFY_ATTEMPTS = 1 + len(RETRY_DELAYS_SECONDS)
DELIVERY_TIMEOUT_SECONDS = 5.0


class NotifyTargetError(ValueError):
    """Callback URL or secret is not acceptable."""


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sign_notify_body(secret: str, body: bytes) -> str:
    """Return a GitHub-style ``sha256=`` hex HMAC over the raw POST body."""

    digest = hmac.new(str(secret).encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_notify_signature(secret: str, body: bytes, header: str) -> bool:
    """True when ``header`` is the HMAC of ``body`` under ``secret``."""

    expected = sign_notify_body(secret, body)
    provided = str(header or "")
    try:
        return bool(provided) and hmac.compare_digest(expected, provided)
    except (TypeError, ValueError):
        return False


def session_notify_payload(record: Mapping[str, Any]) -> dict[str, Any]:
    """Signed-body fields: outcome identity without the shared secret."""

    return {
        "event": NOTIFY_EVENT,
        "error": record.get("error"),
        "goal": record.get("goal"),
        "outcome": record.get("outcome"),
        "plan_digest": record.get("plan_digest"),
        "session_digest": record.get("session_digest"),
        "session_id": record.get("session_id"),
        "status": record.get("status"),
    }


def public_session_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return the public session fields and indicate whether a callback secret was configured."""

    public = dict(record)
    public.pop("input_digests", None)
    if "notify_secret" in public:
        public.pop("notify_secret", None)
        public["notify_secret_present"] = True
    return public


def _host_is_loopback(host: str) -> bool:
    hostname = str(host or "").strip()
    if not hostname:
        return False
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return False
        if not address.is_loopback:
            return False
    return True


def validate_notify_url(url: Any) -> str:
    """Return a normalized loopback http(s) URL, or raise ``NotifyTargetError``."""

    if not isinstance(url, str) or not url.strip():
        raise NotifyTargetError("notify_url must be a non-empty http(s) URL")
    parsed = urlparse(url.strip())
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise NotifyTargetError("notify_url must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise NotifyTargetError("notify_url must not contain userinfo")
    host = parsed.hostname
    if not host:
        raise NotifyTargetError("notify_url must include a hostname")
    if parsed.query or parsed.fragment:
        raise NotifyTargetError("notify_url must not include a query or fragment")
    if not _host_is_loopback(host):
        raise NotifyTargetError("notify_url host must resolve only to loopback")
    return url.strip()


def validate_notify_secret(secret: Any) -> str:
    if not isinstance(secret, str):
        raise NotifyTargetError("notify_secret must be a string")
    if len(secret) < MIN_SECRET_CHARS or len(secret) > MAX_SECRET_CHARS:
        raise NotifyTargetError(
            f"notify_secret must be {MIN_SECRET_CHARS}–{MAX_SECRET_CHARS} characters"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in secret):
        raise NotifyTargetError("notify_secret must not contain control characters")
    return secret


def normalize_notify_spec(notify_url: Any, notify_secret: Any) -> tuple[str, str] | tuple[None, None]:
    """Validate the pair. Both absent is fine; one without the other is not."""

    url_set = notify_url is not None and str(notify_url).strip() != ""
    secret_set = notify_secret is not None and str(notify_secret) != ""
    if not url_set and not secret_set:
        return None, None
    if url_set != secret_set:
        raise NotifyTargetError("notify_url and notify_secret must be supplied together")
    return validate_notify_url(notify_url), validate_notify_secret(notify_secret)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


def retry_after_deadline(value: str, now: datetime) -> datetime | None:
    """Resolve a delay or HTTP date when the response arrives. Keep very long valid delays in the future."""
    text = value.strip()
    if text.isascii() and text.isdecimal():
        digits = text.lstrip("0")
        if len(digits) <= 12:
            try:
                return now + timedelta(seconds=int(digits or "0"))
            except OverflowError:
                pass
        return datetime.max.replace(tzinfo=timezone.utc)
    return parse_http_date(text)


def post_session_notify(
    url: str,
    secret: str,
    record: Mapping[str, Any],
    *,
    timeout: float = DELIVERY_TIMEOUT_SECONDS,
) -> tuple[int, str, float | None]:
    """POST one signed outcome and capture the receiver's earliest retry time."""

    try:
        target = validate_notify_url(url)
    except NotifyTargetError as exc:
        return 0, str(exc), None
    parsed = urlparse(target)
    if not parsed.hostname or not _host_is_loopback(parsed.hostname):
        return 0, "notify_url host must resolve only to loopback", None
    body = _canonical(session_notify_payload(record)).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "User-Agent": NOTIFY_USER_AGENT,
        SIGNATURE_HEADER: sign_notify_body(secret, body),
    }
    request = urllib.request.Request(target, data=body, headers=headers, method="POST")
    try:
        with _opener().open(request, timeout=timeout) as response:
            status = int(response.status)
    except urllib.error.HTTPError as error:
        with error:
            status = int(error.code)
            deadline = None
            if should_retry_notify(status, ""):
                deadline = retry_after_deadline(error.headers.get("Retry-After", ""), datetime.now(timezone.utc))
            return status, f"http_error:{status}", deadline.timestamp() if deadline else None
    except urllib.error.URLError as error:
        return 0, f"unreachable:{error.reason}", None
    except (TimeoutError, OSError) as error:
        return 0, f"{type(error).__name__}:{error}", None
    return status, "" if 200 <= status < 300 else f"http_status:{status}", None


def deliver_session_notify(
    url: str, secret: str, record: Mapping[str, Any], *, timeout: float = DELIVERY_TIMEOUT_SECONDS,
) -> tuple[int, str]:
    """Send one outcome and return the status and error to an in-process caller."""
    status, error, _ = post_session_notify(url, secret, record, timeout=timeout)
    return status, error


def should_retry_notify(status: int, error: str) -> bool:
    return status in (0, 429) or status >= 500
