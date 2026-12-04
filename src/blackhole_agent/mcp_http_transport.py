"""Streamable HTTP transport for hosted MCP sessions and a loopback echo peer."""

from __future__ import annotations

import json
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPSConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from blackhole_agent.capability_compounder import (
    Capability,
    default_ledger_path,
    legacy_pipeline_was_used,
    load_ledger,
    register_capability,
    save_ledger,
    utc_now_iso,
)
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
from blackhole_agent.mcp_client import (
    CLIENT_INFO,
    DEFAULT_ELICITATION_CONTENT,
    DEFAULT_PROTOCOL_VERSION,
    McpHttpTransportError,
    McpProtocolError,
    McpRequestCancelled,
    McpStdioSession,
    _McpRequestMethods,
    _extract_text,
    _mcp_proof_command,
    echo_server_command,
    elicitation_reply,
    is_jsonrpc_server_request,
    is_mcp_transport_failure,
    reverse_channel_reply,
)
from blackhole_agent.mcp_echo_server import handle_message
from blackhole_agent.mcp_handshake_isolation import (
    DEAD_HANDSHAKE_TIMEOUT_SECONDS,
    LIVE_HANDSHAKE_TIMEOUT_SECONDS,
    McpPluginSpec,
    connect_mcp_plane,
)
from blackhole_agent.session_notify import retry_after_deadline

SCHEMA_VERSION = 1
MCP_HTTP_ID = "capability.mcp-http-transport"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ACCEPT = "application/json, text/event-stream"
SSE_ACCEPT = "text/event-stream"
_SSE_LINE_END = re.compile(rb"\r\n|\r|\n")
_RETRYABLE_STREAM_STATUS = {408, 429, 502, 503, 504}
_WATCH_METHODS = {"resources/subscribe", "resources/unsubscribe"}
_CANCEL_NOTICE_SECONDS = 1.0

MCP_HTTP_DONE_WHEN = (
    f"capability_exists:{MCP_HTTP_ID};"
    f"capability_proved:{MCP_HTTP_ID};"
    "no_skill_route"
)
MCP_HTTP_GOAL = (
    "Repair MCP streamable HTTP transport: a spec-compliant plugin that speaks "
    "HTTP POST and SSE instead of stdio never completes initialize, so hosted "
    "MCP servers never serve tools on the live plane."
)


class HttpEchoHandle:
    """Loopback streamable-HTTP MCP echo server."""

    def __init__(self, url: str, server: ThreadingHTTPServer, thread: threading.Thread) -> None:
        self.url = url
        self.server = server
        self.thread = thread


class _SessionHttpHandler(HTTPSHandler, HTTPHandler):
    """Register the socket before urllib starts using or detaches it."""

    def __init__(self, own_connection: Callable[[HTTPConnection], HTTPConnection]) -> None:
        super().__init__()
        self.own_connection = own_connection

    def do_open(self, factory: Callable[..., HTTPConnection], request: Request, **options: Any) -> HTTPResponse:
        def connect(*args, **kwargs):
            return self.own_connection(factory(*args, **kwargs))

        return super().do_open(connect, request, **options)


def http_stdio_silent_command() -> list[str]:
    """Process that only speaks HTTP; stdio initialize never arrives."""

    return [sys.executable, "-u", "-m", "blackhole_agent.mcp_http_transport", "silent"]


def encode_sse_jsonrpc(payload: Mapping[str, Any]) -> bytes:
    body = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=True)
    return f"event: message\ndata: {body}\n\n".encode("utf-8")


@dataclass
class _SseCursor:
    event_id: bytes = b""
    retry_seconds: float = 1.0


def _sse_messages(chunks: Iterable[bytes], cursor: _SseCursor | None = None) -> Iterator[dict[str, Any]]:
    """Frame the decoded HTTP body before decoding UTF-8 or dispatching JSON-RPC."""
    cursor = cursor if cursor is not None else _SseCursor()
    line, data, event_id = bytearray(), [], cursor.event_id
    first_line, skip_lf = True, False
    for chunk in chunks:
        start = int(skip_lf and chunk.startswith(b"\n"))
        skip_lf = chunk.endswith(b"\r")
        for ending in _SSE_LINE_END.finditer(chunk, start):
            line.extend(chunk[start:ending.start()])
            start = ending.end()
            field_line = bytes(line)
            line.clear()
            if first_line:
                field_line = field_line.removeprefix(b"\xef\xbb\xbf")
                first_line = False
            if not field_line:
                cursor.event_id = event_id
                if data:
                    with suppress(json.JSONDecodeError):
                        message = json.loads(b"\n".join(data).decode("utf-8", errors="replace"))
                        if isinstance(message, dict):
                            yield message
                    data.clear()
            else:
                field, _, value = field_line.partition(b":")
                value = value.removeprefix(b" ")
                if field == b"data":
                    data.append(value)
                elif field == b"id" and b"\0" not in value:
                    event_id = value
                elif field == b"retry" and value.isdigit():
                    digits = value.lstrip(b"0")
                    cursor.retry_seconds = int(digits or b"0") / 1000 if len(digits) <= 12 else float("inf")
        line.extend(chunk[start:])


def parse_sse_event(raw: bytes | str) -> dict[str, Any] | None:
    """Parse one SSE event, including a caller-supplied frame without its delimiter."""
    body = raw.encode("utf-8") if isinstance(raw, str) else raw
    return next(_sse_messages((body + b"\r\n\r\n",)), None)


def parse_sse_jsonrpc(raw: bytes | str, request_id: Any) -> dict[str, Any]:
    body = raw.encode("utf-8") if isinstance(raw, str) else raw
    for message in _sse_messages((body,)):
        if _matches_response(message, request_id):
            return message
    raise McpProtocolError(f"timeout waiting for response id={request_id}")


def _matches_response(message: Mapping[str, Any], request_id: Any) -> bool:
    return message.get("id") == request_id and ("result" in message or "error" in message)


def _response_events(response: HTTPResponse, cursor: _SseCursor | None = None) -> Iterator[dict[str, Any]]:
    return _sse_messages(iter(lambda: response.read1(65536), b""), cursor)


def _interrupt_socket(sock: socket.socket) -> None:
    # Do not clear an SSLSocket's state from the interrupting thread.
    with suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _http_failure_kind(error: OSError | HTTPException, ends_at: float) -> str:
    cause = error.reason if isinstance(error, URLError) else error
    if isinstance(cause, TimeoutError) or time.monotonic() >= ends_at:
        return "timeout"
    for error_type, kind in (
        (ConnectionRefusedError, "connection_refused"),
        (ConnectionError, "connection_closed"),
        (socket.gaierror, "name_resolution"),
        (ssl.SSLError, "tls_failure"),
        (HTTPException, "invalid_http"),
    ):
        if isinstance(cause, error_type):
            return kind
    return "network_failure"


class _ResponseDeadline:
    """Interrupt a pending RPC even while incoming bytes keep socket reads active."""

    def __init__(self, timeout: float, limit: float = float("inf")) -> None:
        self.ends_at = min(time.monotonic() + timeout, limit)
        self._socket_ends_at = self.ends_at
        self.cancelled = False
        self._finished = False
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._timer = self._start_timer(self.remaining(), self._expire)

    @staticmethod
    def _start_timer(delay: float, callback: Callable[[], None]) -> threading.Timer:
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        timer.start()
        return timer

    def schedule_cancellation(self, delay: float, notify: Callable[[], None]) -> None:
        with self._lock:
            delay = max(0, delay)
            cancel_at = time.monotonic() + delay
            if cancel_at < self.ends_at:
                # A Windows socket read can outlive local shutdown. Bound sockets opened during recovery.
                self._socket_ends_at = min(self.ends_at, cancel_at + _CANCEL_NOTICE_SECONDS)
                self._timer.cancel()
                self._timer = self._start_timer(delay, partial(self._cancel_remote, notify))

    def _cancel_remote(self, notify: Callable[[], None]) -> None:
        with self._lock:
            if self._finished:
                return
            self.cancelled = True
        try:
            notify()
        finally:
            self._expire()

    def remaining(self, *, socket_wait: bool = False) -> float:
        remaining = (self._socket_ends_at if socket_wait else self.ends_at) - time.monotonic()
        if remaining <= 0 or self.cancelled:
            raise TimeoutError("MCP HTTP response deadline exceeded")
        return remaining

    def watch(self, owner: ExitStack, sock: socket.socket) -> None:
        with self._lock:
            self.remaining()
            self._sockets.add(sock)
        owner.callback(self._forget, sock)

    def _forget(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)

    def _expire(self) -> None:
        with self._lock:
            for sock in self._sockets:
                _interrupt_socket(sock)

    def cancel(self, *, delivering_result: bool = False) -> None:
        with self._lock:
            if delivering_result:
                self.remaining()
            self._finished = True
            self._timer.cancel()
            self._sockets.clear()


class _McpHttpEchoServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _McpHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    offer_post_sse = True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
        return

    def do_POST(self) -> None:  # noqa: N802 - stdlib
        if self.path.rstrip("/") not in {"", "/mcp"}:
            self.send_error(404, "not an MCP endpoint")
            return
        message = self._parse_post(self._read_body())
        if message is not None:
            self._dispatch_post(message)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _parse_post(self, raw: bytes) -> dict[str, Any] | None:
        try:
            message = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._write_rpc(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
                status=400,
            )
            return None
        if not isinstance(message, dict):
            self._write_rpc(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}},
                status=400,
            )
            return None
        return message

    def _dispatch_post(self, message: dict[str, Any]) -> None:
        response = handle_message(message)
        session = self.headers.get("Mcp-Session-Id") or ""
        if str(message.get("method") or "") == "initialize":
            session = uuid.uuid4().hex
        if response is None:
            self._accepted(session)
        else:
            self._write_rpc(response, session=session)

    def _accepted(self, session: str) -> None:
        self.send_response(202)
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()

    def _write_rpc(
        self,
        payload: Mapping[str, Any],
        *,
        status: int = 200,
        session: str = "",
    ) -> None:
        accept = (self.headers.get("Accept") or "").lower()
        prefer_sse = self.offer_post_sse and "text/event-stream" in accept and "application/json" not in accept
        if prefer_sse:
            body = encode_sse_jsonrpc(payload)
            content_type = "text/event-stream"
        else:
            body = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            content_type = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _running_http_fixture(
    server: ThreadingHTTPServer, *, before_shutdown: Callable[[], None] | None = None,
) -> Iterator[threading.Thread]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield thread
    finally:
        if before_shutdown is not None:
            before_shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def start_http_echo_server() -> Iterator[HttpEchoHandle]:
    """Serve the in-repo echo tools over loopback streamable HTTP."""
    server = _McpHttpEchoServer(("127.0.0.1", 0), _McpHttpHandler)
    with _running_http_fixture(server) as thread:
        host, port = server.server_address[:2]
        yield HttpEchoHandle(url=f"http://{host}:{port}/mcp", server=server, thread=thread)


@dataclass
class _HttpSessionState:
    session_id: str = ""
    protocol_version: str = ""
    event_socket: socket.socket | None = None
    stream_open: bool = False
    stream_error: str = ""
    retired: threading.Event = field(default_factory=threading.Event)

    def retire(self) -> None:
        self.retired.set()
        if self.event_socket is not None:
            _interrupt_socket(self.event_socket)


@contextmanager
def _lock_until(lock, deadline_at: float) -> Iterator[None]:
    if not lock.acquire(timeout=max(0, deadline_at - time.monotonic())):
        raise McpProtocolError("timeout waiting for MCP HTTP session")
    try:
        yield
    finally:
        lock.release()


class _ExpiredHttpSession(McpProtocolError):
    """The peer refused a POST bearing a session ID before dispatch."""


def _retryable_session_error(error: McpProtocolError) -> bool:
    if isinstance(error, McpHttpTransportError):
        return error.kind in {"timeout", "connection_closed", "connection_refused", "name_resolution", "network_failure"}
    return isinstance(error, _ExpiredHttpSession) or error.status_code in _RETRYABLE_STREAM_STATUS


class McpHttpSession(_McpRequestMethods):
    """A streamable HTTP client with an optional GET listener for server events."""

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 30.0,
        accept: str = DEFAULT_ACCEPT,
        listen_event_stream: bool = True,
        answer_elicitation: bool = True,
        elicitation_action: str = "accept",
        elicitation_content: Mapping[str, Any] | None = None,
        access_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        authorize_on_401: bool = False,
        validate_structured: bool = True,
    ) -> None:
        self.url = str(url).rstrip("/")
        self.timeout_seconds = float(timeout_seconds)
        self.accept = str(accept or DEFAULT_ACCEPT)
        self.listen_event_stream = bool(listen_event_stream)
        self.answer_elicitation = bool(answer_elicitation)
        self.elicitation_action = str(elicitation_action or "accept")
        self.elicitation_content = dict(elicitation_content or DEFAULT_ELICITATION_CONTENT)
        self.access_token = str(access_token or "")
        self.client_id = str(client_id or "")
        self.client_secret = str(client_secret or "")
        self.authorize_on_401 = bool(authorize_on_401)
        self.validate_structured = bool(validate_structured)
        self._session = _HttpSessionState()
        self.server_info: dict[str, Any] = {}
        self.answered_requests: list[dict[str, Any]] = []
        self.server_notifications: list[dict[str, Any]] = []
        self.tool_names: list[str] = []
        self.tool_output_schemas: dict[str, dict[str, Any]] = {}
        self.tool_list_count = 0
        self.last_tools_cursor = ""
        self.last_www_authenticate = ""
        self.resource_metadata_url = ""
        self.token_endpoint = ""
        self._next_id = 0
        self._closed = threading.Event()
        self._auth_lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._watch_lock = threading.RLock()
        self._subscriptions: set[str] = set()
        self.subscription_errors: dict[str, str] = {}
        self._transport_lock = threading.Lock()
        self._sockets: set[socket.socket] = set()

    def start(self) -> "McpHttpSession":
        self._session_for(time.monotonic() + self.timeout_seconds, expired=self._session)
        return self

    @property
    def session_id(self) -> str:
        return self._session.session_id

    @property
    def protocol_version(self) -> str:
        return self._session.protocol_version

    @property
    def event_stream_open(self) -> bool:
        return self._session.stream_open and not self._closed.is_set()

    @property
    def event_stream_error(self) -> str:
        return self._session.stream_error

    def _session_for(self, deadline_at: float, *, expired: _HttpSessionState | None = None,
                     watches_only: bool = False) -> _HttpSessionState:
        # Watch changes and renewals take the watch lock first. Independent tool calls only need the session.
        watches = _lock_until(self._watch_lock, deadline_at) if expired is not None else nullcontext()
        with watches, _lock_until(self._session_lock, deadline_at):
            if self._session is expired and (not watches_only or self._subscriptions):
                return self._initialize(deadline_at)
            return self._session

    def _initialize(self, deadline_at: float) -> _HttpSessionState:
        session = _HttpSessionState()
        client_capabilities: dict[str, Any] = {"roots": {}}
        if self.answer_elicitation:
            client_capabilities["elicitation"] = {}
        handshake = self._request(
            session,
            "initialize",
            {
                "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                "capabilities": client_capabilities,
                "clientInfo": CLIENT_INFO,
            }, deadline_at,
        )
        if not isinstance(handshake, Mapping) or "serverInfo" not in handshake:
            raise McpProtocolError(f"malformed initialize result: {handshake!r}")
        session.protocol_version = str(handshake.get("protocolVersion") or "")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                   session=session, expect_response=False, deadline_at=deadline_at)
        try:
            if self.listen_event_stream:
                self._try_open_event_stream(session, deadline_at)
            # A peer can send an update before acknowledging the corresponding subscribe.
            errors = {}
            for uri in sorted(self._subscriptions):
                try:
                    self._request(session, "resources/subscribe", {"uri": uri}, deadline_at)
                except McpProtocolError as exc:
                    if _retryable_session_error(exc):
                        raise
                    errors[uri] = str(exc)
            with self._transport_lock:
                self._check_open()
                self._session.retire()
                self.subscription_errors = errors
                self.server_info = dict(handshake.get("serverInfo") or {})
                self._session = session
        except BaseException:
            with self._transport_lock:
                session.retire()
            raise
        return session

    def _headers(self, accept: str, session: _HttpSessionState) -> dict[str, str]:
        headers = {"Accept": accept}
        if session.session_id:
            headers["Mcp-Session-Id"] = session.session_id
        if session.protocol_version:
            headers["MCP-Protocol-Version"] = session.protocol_version
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _check_open(self) -> None:
        if self._closed.is_set():
            raise McpProtocolError("MCP HTTP session is closed")

    def _own_connection(self, owner: ExitStack, connection: HTTPConnection, *,
                        deadline: _ResponseDeadline | None = None) -> HTTPConnection:
        self._check_open()
        sock: socket.socket | None = None

        def release() -> None:
            with self._transport_lock:
                if sock is not None:
                    self._sockets.discard(sock)
            connection.close()

        owner.callback(release)
        connection.connect()
        sock = connection.sock
        if sock is None:
            raise OSError("MCP HTTP connection did not open a socket")
        if deadline is not None:
            deadline.watch(owner, sock)
        with self._transport_lock:
            self._check_open()
            self._sockets.add(sock)
        return connection

    def _dispatch_events(self, messages: Iterator[dict[str, Any]], session: _HttpSessionState) -> None:
        for message in messages:
            if self._closed.is_set() or session.retired.is_set():
                return
            self._handle_event_message(message, session)

    def _drain_post_events(
        self, pending: Iterator[dict[str, Any]], owner: ExitStack, session: _HttpSessionState,
    ) -> None:
        """Keep reading the POST body after handing the result to the caller."""

        def pump() -> None:
            with owner, suppress(OSError, HTTPException):
                self._dispatch_events(pending, session)

        try:
            threading.Thread(target=pump, daemon=True).start()
        except RuntimeError:
            owner.close()
            raise

    def _open_request(self, owner: ExitStack, deadline: _ResponseDeadline, request: Request) -> HTTPResponse:
        handler = _SessionHttpHandler(partial(self._own_connection, owner, deadline=deadline))
        return build_opener(ProxyHandler({}), handler).open(request, timeout=deadline.remaining(socket_wait=True))

    def _record_challenge(self, response: HTTPError | HTTPResponse) -> str:
        challenge = str(response.headers.get("WWW-Authenticate") or "")
        if challenge:
            self.last_www_authenticate = challenge
        return challenge

    def _post_events(self, response: HTTPResponse, owner: ExitStack, request_id: Any,
                     deadline: _ResponseDeadline, session: _HttpSessionState) -> dict[str, Any] | None:
        cursor = _SseCursor()
        with ExitStack() as resumed:
            while True:
                pending = _response_events(response, cursor)
                try:
                    for message in pending:
                        self._check_open()
                        if _matches_response(message, request_id):
                            deadline.cancel(delivering_result=True)
                            self._drain_post_events(pending, owner.pop_all(), session)
                            return message
                        deadline.remaining()
                        self._handle_event_message(message, session, deadline_at=deadline.ends_at)
                except (OSError, HTTPException):
                    if not cursor.event_id:
                        raise
                owner.close()
                self._check_open()
                # The POST may already have performed its effect. Only reconnect to its response stream.
                if not cursor.event_id or cursor.retry_seconds >= deadline.remaining():
                    return None
                self._closed.wait(cursor.retry_seconds)
                self._check_open()
                owner = resumed
                response, _ = self._get_event_response(owner, session, deadline, last_event_id=cursor.event_id)
                content_type = response.headers.get_content_type()
                if response.status != 200 or content_type != SSE_ACCEPT:
                    raise McpProtocolError(
                        f"cannot resume MCP response stream: GET returned {response.status} {content_type}",
                        status_code=response.status,
                    )

    def _post(self, payload: Mapping[str, Any], *, session: _HttpSessionState, expect_response: bool,
              deadline_at: float = float("inf"), cancel_after: float | None = None,
              retry_auth: bool = True) -> dict[str, Any] | None:
        self._check_open()
        body = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        headers = {**self._headers(self.accept, session), "Content-Type": "application/json"}
        request_id = payload.get("id")
        deadline = None
        try:
            with ExitStack() as owner, ExitStack() as request_scope:
                deadline = _ResponseDeadline(self.timeout_seconds, deadline_at)
                request_scope.callback(deadline.cancel)
                wire_body: bytes | Iterator[bytes] = body
                if cancel_after is not None:
                    def cancel_remote() -> None:
                        with suppress(McpProtocolError):
                            self._post({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {
                                "requestId": request_id, "reason": "caller cancellation timer",
                            }}, session=session, expect_response=False,
                                       deadline_at=min(deadline.ends_at, time.monotonic() + _CANCEL_NOTICE_SECONDS),
                                       retry_auth=False)

                    def send_body() -> Iterator[bytes]:
                        yield body
                        # http.client asks for the next chunk after sending the current one.
                        deadline.schedule_cancellation(cancel_after, cancel_remote)

                    wire_body = send_body()
                    headers["Content-Length"] = str(len(body))
                request = Request(self.url, data=wire_body, headers=headers, method="POST")
                try:
                    response = self._open_request(owner, deadline, request)
                except HTTPError as error:
                    if error.code != 401 or not retry_auth:
                        raise
                    challenge = self._record_challenge(error)
                    error.close()
                    owner.close()
                    sent_token = headers.get("Authorization", "").removeprefix("Bearer ")
                    if not self._authorize(challenge, sent_token, deadline):
                        raise
                    # Only a refusal of the original POST can repeat its body. Its timer is already armed.
                    headers["Authorization"] = f"Bearer {self.access_token}"
                    response = self._open_request(owner, deadline, Request(self.url, data=body, headers=headers))
                response = owner.enter_context(response)
                deadline.remaining()
                if payload.get("method") == "initialize":
                    session.session_id = response.headers.get("Mcp-Session-Id") or ""
                if not expect_response or response.status == 202:
                    return None
                if response.headers.get_content_type() == SSE_ACCEPT:
                    result = self._post_events(response, owner, request_id, deadline, session)
                    if result is None:
                        deadline.remaining()
                    return result
                raw = response.read()
                self._check_open()
                deadline.cancel(delivering_result=True)
        except HTTPError as error:
            www = self._record_challenge(error)
            status_code = int(error.code)
            with suppress(OSError):
                error.close()
            self._check_open()
            assert deadline is not None
            if deadline.cancelled:
                raise McpRequestCancelled(f"MCP tool request id={request_id} cancelled by caller") from error
            expired = status_code == 404 and expect_response and headers.get("Mcp-Session-Id")
            error_type = _ExpiredHttpSession if expired else McpProtocolError
            raise error_type(
                f"http {status_code} waiting for response id={request_id}",
                status_code=status_code, www_authenticate=www,
            ) from error
        except (McpProtocolError, OSError, HTTPException) as error:
            self._check_open()
            if deadline is not None and deadline.cancelled:
                raise McpRequestCancelled(f"MCP tool request id={request_id} cancelled by caller") from error
            if isinstance(error, McpProtocolError):
                raise
            kind = _http_failure_kind(error, deadline.ends_at if deadline is not None else deadline_at)
            raise McpHttpTransportError(kind, str(payload.get("method") or "reverse response"), request_id) from error
        try:
            message = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise McpProtocolError(f"malformed HTTP JSON-RPC for id={request_id}") from error
        if not isinstance(message, dict):
            raise McpProtocolError(f"malformed HTTP JSON-RPC for id={request_id}")
        return message

    def request(self, method: str, params: Mapping[str, Any] | None = None, *,
                cancel_after: float | None = None) -> Any:
        started_at = time.monotonic()
        deadline_at = started_at + self.timeout_seconds
        # A watch acknowledgement and a session replacement must agree on which URIs to restore.
        watch = method in _WATCH_METHODS
        with _lock_until(self._watch_lock, deadline_at) if watch else nullcontext():
            session = self._session_for(deadline_at)
            try:
                result = self._request(session, method, params, deadline_at, cancel_after)
            except _ExpiredHttpSession:
                current = self._session_for(deadline_at, expired=session)
                if cancel_after is not None:
                    cancel_after -= time.monotonic() - started_at
                    if cancel_after <= 0:
                        raise McpRequestCancelled("MCP tool request cancelled during session initialization") from None
                result = self._request(current, method, params, deadline_at, cancel_after)
            if watch and isinstance(uri := (params or {}).get("uri"), str):
                if method == "resources/subscribe":
                    self._subscriptions.add(uri)
                else:
                    self._subscriptions.discard(uri)
                self.subscription_errors.pop(uri, None)
            return result

    def _request(self, session: _HttpSessionState, method: str, params: Mapping[str, Any] | None,
                 deadline_at: float, cancel_after: float | None = None) -> Any:
        with self._transport_lock:
            self._next_id += 1
            request_id = self._next_id
        response = self._post(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": dict(params or {}),
            },
            session=session,
            expect_response=True,
            deadline_at=deadline_at,
            cancel_after=cancel_after if method == "tools/call" else None,
        )
        if not isinstance(response, dict):
            raise McpProtocolError(f"timeout waiting for response id={request_id}")
        if "error" in response:
            error = response["error"]
            if not isinstance(error, dict):
                raise McpProtocolError(f"malformed JSON-RPC error for method {method}")
            raise McpProtocolError(
                f"JSON-RPC error {error.get('code')}: {error.get('message')} for method {method}"
            )
        if method in _WATCH_METHODS:
            ack_id = response.get("id")
            if type(ack_id) is not int or ack_id != request_id or not isinstance(response.get("result"), dict):
                raise McpProtocolError(f"malformed {method} acknowledgement for id={request_id}")
        return response.get("result")

    def _authorize(self, www_authenticate: str, sent_token: str, deadline: _ResponseDeadline) -> bool:
        from blackhole_agent.mcp_http_auth import exchange_client_credentials, parse_www_authenticate

        if not self.authorize_on_401 or not self.client_secret:
            return False
        challenge = parse_www_authenticate(www_authenticate)
        if challenge.get("scheme", "").lower() != "bearer" or (sent_token and challenge.get("error") != "invalid_token"):
            return False
        try:
            with ExitStack() as owner:
                while not self._auth_lock.acquire(timeout=min(0.1, deadline.remaining())):
                    self._check_open()
                owner.callback(self._auth_lock.release)
                self._check_open()
                if sent_token and not self.token_endpoint:
                    return False
                # Concurrent requests challenged for the same token share its replacement.
                if sent_token != self.access_token:
                    return bool(self.access_token)
                metadata_url = self.resource_metadata_url or challenge.get("resource_metadata", "")
                token, endpoint = exchange_client_credentials(
                    metadata_url, client_id=self.client_id, client_secret=self.client_secret, resource=self.url,
                    token_endpoint=self.token_endpoint, open_request=partial(self._open_request, owner, deadline),
                )
                deadline.remaining()
                self._check_open()
                self.resource_metadata_url, self.token_endpoint, self.access_token = metadata_url, endpoint, token
                return token != sent_token
        except TimeoutError as error:
            raise McpProtocolError("timeout waiting for MCP HTTP authorization") from error

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        deadline_at = time.monotonic() + self.timeout_seconds
        self._post(
            {"jsonrpc": "2.0", "method": method, "params": dict(params or {})},
            session=self._session_for(deadline_at), expect_response=False, deadline_at=deadline_at,
        )

    def call_tool(self, name: str, arguments: Mapping[str, Any], *,
                  cancel_after: float | None = None) -> dict[str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": dict(arguments)}, cancel_after=cancel_after)
        return self._tool_result(name, result)

    def _get_event_response(
        self, owner: ExitStack, session: _HttpSessionState, deadline: _ResponseDeadline, *,
        last_event_id: bytes = b"", subscription: bool = False,
    ) -> tuple[HTTPResponse, socket.socket]:
        url = urlsplit(self.url)
        connection_type = HTTPSConnection if url.scheme == "https" else HTTPConnection
        target = (url.path or "/") + (f"?{url.query}" if url.query else "")
        retry_auth = True
        while True:
            with ExitStack() as attempt:
                connection = self._own_connection(
                    attempt, connection_type(url.netloc, timeout=deadline.remaining(socket_wait=True)), deadline=deadline,
                )
                sock = connection.sock
                assert sock is not None
                if subscription:
                    # Retirement must also interrupt a reconnect still waiting for its HTTP headers.
                    with self._transport_lock:
                        if session.retired.is_set():
                            raise McpProtocolError("MCP HTTP session was retired")
                        session.event_socket = sock
                headers = self._headers(SSE_ACCEPT, session)
                request_headers: dict[str, str | bytes] = {**headers, "Cache-Control": "no-cache"}
                if last_event_id:
                    request_headers["Last-Event-ID"] = last_event_id
                connection.request("GET", target, headers=request_headers)
                response = attempt.enter_context(connection.getresponse())
                if response.status != 401:
                    owner.enter_context(attempt.pop_all())
                    return response, sock
                challenge = self._record_challenge(response)
            sent_token = headers.get("Authorization", "").removeprefix("Bearer ")
            if not retry_auth or not self._authorize(challenge, sent_token, deadline):
                raise McpProtocolError("GET returned 401 Unauthorized", status_code=401, www_authenticate=challenge)
            retry_auth = False

    def _try_open_event_stream(self, session: _HttpSessionState, deadline_at: float) -> None:
        """Best-effort GET SSE; POST-only hosted plugins stay on the plane."""
        remaining = deadline_at - time.monotonic()
        if self._closed.is_set() or not session.session_id or remaining <= 0:
            return
        ready = threading.Event()
        threading.Thread(target=self._listen_event_stream, args=(session, deadline_at, ready), daemon=True).start()
        ready.wait(min(5, remaining))

    def _listen_event_stream(self, session: _HttpSessionState, deadline_at: float, ready: threading.Event) -> None:
        """One listener owns this session's GET cursor across disconnects."""
        cursor = _SseCursor()
        backoff = 0.25
        opened = False
        while True:
            previous_id, error = cursor.event_id, ""
            retry_after = 0.0
            try:
                if session.retired.is_set():
                    return
                with ExitStack() as owner:
                    deadline = _ResponseDeadline(min(5, self.timeout_seconds), deadline_at)
                    owner.callback(deadline.cancel)
                    response, sock = self._get_event_response(owner, session, deadline, last_event_id=cursor.event_id,
                                                              subscription=True)
                    deadline.cancel(delivering_result=True)
                    if response.status == 200 and response.headers.get_content_type() == SSE_ACCEPT:
                        sock.settimeout(None)
                        with self._transport_lock:
                            if session.retired.is_set():
                                return
                            session.stream_open, session.stream_error = True, ""
                        opened = True
                        ready.set()
                        self._dispatch_events(_response_events(response, cursor), session)
                    elif response.status == 404 and opened and self._subscriptions:
                        owner.close()
                        self._session_for(time.monotonic() + self.timeout_seconds, expired=session, watches_only=True)
                        return
                    elif response.status == 204:
                        return
                    else:
                        error = f"GET returned {response.status} {response.reason}"
                        if response.status not in _RETRYABLE_STREAM_STATUS:
                            return
                        now = datetime.now(timezone.utc)
                        until = retry_after_deadline(response.headers.get("Retry-After", ""), now)
                        if until is not None:
                            retry_after = (until - now).total_seconds()
            except McpProtocolError as exc:
                error = str(exc)
                if not _retryable_session_error(exc):
                    return
            except (OSError, HTTPException) as exc:
                error = str(exc)
            finally:
                with self._transport_lock:
                    session.event_socket = None
                    if not session.retired.is_set():
                        session.stream_open, session.stream_error = False, error
                ready.set()
            if not cursor.event_id and not (opened and self._subscriptions):
                return
            delay = max(cursor.retry_seconds, retry_after)
            if cursor.event_id == previous_id:
                delay = max(delay, backoff)
                backoff = min(30, backoff * 2)
            else:
                backoff = 0.25
            retry_at = time.monotonic() + delay
            while (remaining := retry_at - time.monotonic()) > 0:
                if session.retired.wait(min(remaining, threading.TIMEOUT_MAX)):
                    return
            deadline_at = float("inf")

    def _handle_event_message(self, message: Mapping[str, Any], session: _HttpSessionState, *,
                              deadline_at: float = float("inf")) -> None:
        if self._closed.is_set() or session.retired.is_set():
            return
        if not is_jsonrpc_server_request(message):
            if str(message.get("method") or "").startswith("notifications/"):
                self.server_notifications.append(dict(message))
            return
        method = str(message.get("method") or "")
        if method == "elicitation/create" and self.answer_elicitation:
            reply = elicitation_reply(
                message,
                content=self.elicitation_content,
                action=self.elicitation_action,
            )
            error = False
        else:
            reply = reverse_channel_reply(message)
            error = "error" in reply
        self.answered_requests.append(
            {"method": method, "id": message.get("id"), "error": error}
        )
        try:
            self._post(reply, session=session, expect_response=False, deadline_at=deadline_at)
        except McpProtocolError:
            return

    def kill(self) -> None:
        with self._transport_lock:
            self._closed.set()
            self._session.retired.set()
            for sock in self._sockets:
                _interrupt_socket(sock)
            self._sockets.clear()

    def close(self) -> None:
        self.kill()

    def __enter__(self) -> "McpHttpSession":
        try:
            return self.start()
        except BaseException:
            self.close()
            raise

    def __exit__(self, *exc: object) -> None:
        self.close()


def mcp_http_transport_proof_command() -> str:
    return _mcp_proof_command("mcp_http_transport")


def ensure_mcp_http_transport_capability(*, repo_path: Path | None = None) -> Capability:
    """Register the closer on the live ledger once the proof is green."""

    root = (repo_path or REPO_ROOT).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=MCP_HTTP_ID,
        name="MCP streamable HTTP transport",
        description=(
            "A spec-compliant MCP plugin that speaks HTTP POST and SSE instead "
            "of stdio completes initialize on the live plane and serves tools "
            "beside stdio siblings."
        ),
        kind="python",
        entry="blackhole_agent.mcp_http_transport:builtin_mcp_http_transport_proof",
        proof_command=mcp_http_transport_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "unbound.milestone-gate",
            "capability.mcp-handshake-isolation",
        ),
        behavior_paths=(
            "src/blackhole_agent/mcp_http_transport.py",
            "src/blackhole_agent/mcp_handshake_isolation.py",
            "src/blackhole_agent/mcp_client.py",
            "src/blackhole_agent/local_capability_kernel.py",
            "src/blackhole_agent/kernel_leftover.py",
            "src/blackhole_agent/kernel_genesis_diversify.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "Hosted MCP servers that speak streamable HTTP stay on the live "
            "plane: the client POSTs JSON-RPC (JSON or SSE) instead of waiting "
            "for stdio NDJSON that never arrives."
        ),
        tags=("mcp", "http", "transport", "sse", "streamable"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
        source_mission_id="20260830T031507Z-7c20446f",
        source_milestone=1,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def _finish_transport_proof(
    checks: dict[str, bool], *, action: str, catalog_label: str, binding: str, capability_id: str, goal: str,
    done_when: str, register: Callable[[], Capability], excluded_goals: tuple[str, ...] = (),
) -> dict[str, Any]:
    from blackhole_agent.kernel_genesis_bind import _register_proved
    from blackhole_agent.kernel_genesis_diversify import (
        DIVERSITY_CATALOG,
        _prepare_exhausted_catalog,
        bind_gate_passing_successor,
    )
    from blackhole_agent.mission_selection import assess_mission_selection

    with tempfile.TemporaryDirectory(prefix="mcp-http-catalog-") as directory:
        root = Path(directory)
        _prepare_exhausted_catalog(root)
        for item in DIVERSITY_CATALOG:
            if item["id"] != capability_id:
                _register_proved(root, item["id"])
        gate = assess_mission_selection(root, goal, done_when, history=[])
        live_goal, live_done, live_source = bind_gate_passing_successor(root)
    checks[f"exhausted_catalog_rejects_ledger_only_{catalog_label}"] = (
        not gate.accepted and live_goal != goal and live_goal not in excluded_goals
        and capability_id not in live_done and live_source != binding
    )
    checks["exhausted_catalog_stays_unbound_without_gate_passing_successor"] = (live_goal, live_done, live_source) == (
        "", "", "",
    )
    checks["no_skill_route"] = not legacy_pipeline_was_used()
    if ok := all(checks.values()):
        register()
    return {
        "ok": ok,
        "action": action,
        "checks": checks,
        "passed_count": sum(1 for value in checks.values() if value),
        "check_count": len(checks),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
        "mission_goal": goal,
        "done_when": done_when,
    }


def builtin_mcp_http_transport_proof() -> dict[str, Any]:
    """Hermetic proof: HTTP POST/SSE initialize serves hosted MCP tools."""

    from blackhole_agent.kernel_genesis_diversify import DIVERSITY_CATALOG
    from blackhole_agent.mcp_call_isolation import MCP_CALL_GOAL
    from blackhole_agent.mcp_handshake_isolation import MCP_HANDSHAKE_GOAL
    from blackhole_agent.mcp_reverse_channel import MCP_REVERSE_GOAL

    catalog = DIVERSITY_CATALOG
    checks: dict[str, bool] = {}
    checks["denylists_self"] = MCP_HTTP_ID in LOCAL_DENYLIST
    checks["leftover_marker"] = leftover_marker_ids(MCP_HTTP_GOAL) == (MCP_HTTP_ID,)
    checks["reverse_goal_is_not_http"] = MCP_HTTP_ID not in leftover_marker_ids(MCP_REVERSE_GOAL)
    checks["handshake_goal_is_not_http"] = MCP_HTTP_ID not in leftover_marker_ids(MCP_HANDSHAKE_GOAL)
    checks["call_goal_is_not_http"] = MCP_HTTP_ID not in leftover_marker_ids(MCP_CALL_GOAL)
    checks["schema_version"] = SCHEMA_VERSION == 1
    checks["catalog_names_http"] = (
        len(catalog) > 6 and catalog[6]["id"] == MCP_HTTP_ID and catalog[5]["id"] != MCP_HTTP_ID
    )

    naive = McpStdioSession(
        http_stdio_silent_command(),
        timeout_seconds=DEAD_HANDSHAKE_TIMEOUT_SECONDS,
    )
    try:
        stalled = False
        try:
            naive.start()
        except McpProtocolError as exc:
            stalled = is_mcp_transport_failure(exc)
        checks["stdio_cannot_handshake_http_plugin"] = stalled
    finally:
        naive.kill()

    with connect_mcp_plane(
        [
            McpPluginSpec(
                "hosted-stdio",
                http_stdio_silent_command(),
                timeout_seconds=DEAD_HANDSHAKE_TIMEOUT_SECONDS,
            ),
            McpPluginSpec("live", echo_server_command(), timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS),
        ],
        isolate_dead=True,
        isolate_hung_calls=True,
    ) as isolated:
        echoed = _extract_text(isolated.call_tool("live", "echo", {"text": "stdio-sibling"}))
        checks["stdio_plane_isolates_http_only_plugin"] = (
            isolated.plane_failed is False
            and isolated.live_names == ("live",)
            and "hosted-stdio" in isolated.isolated_names
            and echoed == "stdio-sibling"
        )

    with start_http_echo_server() as hosted:
        with McpHttpSession(hosted.url, timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS) as json_session:
            json_session.list_tools()
            echoed = _extract_text(json_session.call_tool("echo", {"text": "via-http"}))
            digest = _extract_text(json_session.call_tool("sha256", {"text": "via-http"}))
            checks["http_json_initialize_serves"] = (
                bool(json_session.server_info.get("name"))
                and json_session.protocol_version == DEFAULT_PROTOCOL_VERSION
                and bool(json_session.session_id)
                and "echo" in json_session.tool_names
                and "sha256" in json_session.tool_names
                and echoed == "via-http"
                and len(digest) == 64
            )

        with McpHttpSession(hosted.url, timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS, accept=SSE_ACCEPT) as sse_session:
            sse_echo = _extract_text(sse_session.call_tool("echo", {"text": "via-sse"}))
            checks["http_sse_initialize_serves"] = sse_echo == "via-sse" and bool(sse_session.session_id)

        with connect_mcp_plane(
            [
                McpPluginSpec(
                    "hosted",
                    timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS,
                    url=hosted.url,
                ),
                McpPluginSpec("live", echo_server_command(), timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS),
            ],
            isolate_dead=True,
            isolate_hung_calls=True,
        ) as mixed:
            hosted_echo = _extract_text(mixed.call_tool("hosted", "echo", {"text": "hosted-ok"}))
            live_echo = _extract_text(mixed.call_tool("live", "echo", {"text": "live-ok"}))
            checks["mixed_http_and_stdio_serve"] = (
                mixed.plane_failed is False
                and mixed.live_names == ("hosted", "live")
                and hosted_echo == "hosted-ok"
                and live_echo == "live-ok"
            )

    return _finish_transport_proof(
        checks, action="mcp_http_transport", catalog_label="http", binding="genesis_bind_http_transport",
        capability_id=MCP_HTTP_ID, goal=MCP_HTTP_GOAL, done_when=MCP_HTTP_DONE_WHEN,
        register=ensure_mcp_http_transport_capability, excluded_goals=(MCP_REVERSE_GOAL,),
    )


def run_silent_http_server() -> int:
    """Stay alive on HTTP only; write nothing to stdout so stdio initialize dies."""

    with start_http_echo_server():
        while True:
            time.sleep(3600)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0] if args else "silent"
    if mode in {"silent", "serve-stdio-silent"}:
        return run_silent_http_server()
    raise SystemExit(f"unknown mcp_http_transport mode: {mode}")


if __name__ == "__main__":
    raise SystemExit(main())
