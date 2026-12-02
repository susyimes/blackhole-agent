"""Read a committed receipt and a subscribed resource after their stream credentials expire."""

import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from blackhole_agent.mcp_client import McpProtocolError, McpRequestCancelled, _extract_text
from blackhole_agent.mcp_http_auth import _ProtectedMcpHandler, _ProtectedMcpServer
from blackhole_agent.mcp_http_transport import McpHttpSession, _running_http_fixture

URI = "orders://invoices"
SESSION = "billing"
VERSION = "2025-11-25"


def event(cursor, **message):
    data = json.dumps({"jsonrpc": "2.0", **message}) if message else ""
    return f"retry: 0\nid: {cursor}\ndata: {data}\n\n".encode()


def update(revision):
    return event(f"watch/{revision}", method="notifications/resources/updated",
                 params={"uri": URI, "_meta": {"revision": revision}})


class BillingPeer(_ProtectedMcpHandler):
    def end_headers(self):
        self.send_header("Connection", "close")
        super().end_headers()

    def stream(self, body, *, after_issue=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not after_issue or self.server.issued.wait(5):
            self.wfile.write(body)

    def do_POST(self):
        peer = self.server
        if self.path == "/token":
            peer.exchanges.append(1)
            return self._token()
        rpc = json.loads(self._read_body())
        method = rpc["method"]
        peer.posts.append(method)
        if not self._bearer_ok():
            return self._challenge()
        if method == "initialize":
            result = {"serverInfo": {"name": "billing", "version": "1"}, "protocolVersion": VERSION,
                      "capabilities": {"resources": {"subscribe": True}, "tools": {}}}
        elif self.headers.get("Mcp-Session-Id") != SESSION:
            return self.send_error(404)
        elif method == "resources/subscribe" and rpc["params"]["uri"] == URI:
            result = {}
        elif method == "tools/call" and rpc["params"]["name"] == "issue":
            peer.receipts.append(f"invoice-{len(peer.receipts) + 1}")
            peer.result = {"id": rpc["id"], "result": {"content": [{"type": "text", "text": peer.receipts[-1]}]}}
            with peer.lock:
                peer.tokens.clear()
            peer.issued.set()
            return self.stream(event("receipt/issued"))
        else:
            return self._accepted(SESSION)
        self._write_rpc({"jsonrpc": "2.0", "id": rpc["id"], "result": result}, session=SESSION)

    def do_GET(self):
        if self.path != "/mcp":
            return super().do_GET()
        peer = self.server
        cursor = self.headers.get("Last-Event-ID")
        if (self.headers.get("Mcp-Session-Id"), self.headers.get("MCP-Protocol-Version"),
                self.headers.get("Accept")) != (SESSION, VERSION, "text/event-stream"):
            return self.send_error(400)
        valid = self._bearer_ok()
        peer.reads.append((cursor, valid))
        if sum(key == cursor for key, _ in peer.reads) > 2:
            peer.extra_attempt.set()
        if not cursor and valid:
            return self.stream(update(1), after_issue=True)
        if not valid or peer.refuse:
            if not valid:
                peer.challenged.wait(timeout=5)  # Both cursors were sent with the original token.
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if cursor == "receipt/issued":
            return self.stream(event("receipt/delivered", **peer.result))
        if cursor == "watch/1":
            return self.stream(update(2))
        if cursor == "watch/2":
            peer.consumed.set()
            self.send_response(204)
            return self.end_headers()
        self.send_error(404)


def billing_peer(handler=BillingPeer, *, refuse=False, readers=2):
    peer = _ProtectedMcpServer(("127.0.0.1", 0), handler)
    peer.refuse, peer.challenged = refuse, threading.Barrier(readers)
    peer.issued, peer.consumed, peer.extra_attempt = (threading.Event() for _ in range(3))
    peer.posts, peer.receipts, peer.exchanges, peer.reads = [], [], [], []
    return peer


def observe(refuse):
    peer = billing_peer(refuse=refuse)
    with _running_http_fixture(peer), McpHttpSession(
        peer.mcp_url, timeout_seconds=7, client_id=peer.client_id, client_secret=peer.client_secret,
        authorize_on_401=True,
    ) as client:
        client.request("resources/subscribe", {"uri": URI})
        try:
            result = _extract_text(client.call_tool("issue", {}))
        except McpProtocolError as error:
            result = [error.status_code, error.www_authenticate]
        until = time.monotonic() + 5
        while not client.event_stream_error and not peer.consumed.is_set() and time.monotonic() < until:
            peer.consumed.wait(0.02)
        if refuse:
            peer.extra_attempt.wait(0.75)
        updates = [msg["params"]["_meta"]["revision"] for msg in client.server_notifications
                   if msg["method"] == "notifications/resources/updated" and msg["params"]["uri"] == URI]
        attempts = {key: [valid for cursor, valid in peer.reads if cursor == key]
                    for key in ("watch/1", "receipt/issued")}
        watch_status = 204 if peer.consumed.is_set() else client.event_stream_error
        if "401" in str(watch_status).split():
            watch_status = 401
        return {"result": result, "updates": updates, "exchanges": len(peer.exchanges), "receipts": peer.receipts,
                "posts": dict(Counter(peer.posts)), "cursor_attempts": attempts, "gets": len(peer.reads),
                "watch_status": watch_status}


def verdict():
    common = {"exchanges": 2, "receipts": ["invoice-1"],
              "cursor_attempts": {"watch/1": [False, True], "receipt/issued": [False, True]},
              "posts": {"initialize": 2, "notifications/initialized": 1, "resources/subscribe": 1, "tools/call": 1}}
    expected = {
        "recovered": {**common, "result": "invoice-1", "updates": [1, 2], "gets": 6, "watch_status": 204},
        "refused": {**common, "result": [401, 'Bearer error="invalid_token"'], "updates": [1],
                    "gets": 5, "watch_status": 401},
    }
    try:
        observed = {"recovered": observe(False), "refused": observe(True)}
    except (McpProtocolError, OSError) as error:
        observed = {"error": str(error)}
    return {"observed": observed, "passed": observed == expected}


def test_stream_reauthorization():
    result = verdict()
    assert result["passed"], result["observed"]


def test_cancel_while_issuer_holds_replacement():
    import pytest

    waiting, release = threading.Event(), threading.Event()

    class HeldIssuer(BillingPeer):
        def _token(self):
            if self.server.issued.is_set():
                waiting.set()
                release.wait(8)
                self.close_connection = True
            else:
                super()._token()

    peer = billing_peer(HeldIssuer, readers=1)
    with _running_http_fixture(peer), ThreadPoolExecutor(1) as pool, McpHttpSession(
        peer.mcp_url, timeout_seconds=7, listen_event_stream=False, client_id=peer.client_id,
        client_secret=peer.client_secret, authorize_on_401=True,
    ) as client:
        result = pool.submit(client.call_tool, "issue", {}, cancel_after=0.8)
        try:
            assert waiting.wait(3)
            with pytest.raises(McpRequestCancelled):
                result.result(timeout=3)
            assert peer.receipts == ["invoice-1"] and peer.posts.count("tools/call") == 1
        finally:
            release.set()


if __name__ == "__main__":
    print(json.dumps(verdict()))
