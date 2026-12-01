"""Watch a subscribed resource across a torn event, a failed reconnect and a clean EOF."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from blackhole_agent.mcp_client import McpProtocolError
from blackhole_agent.mcp_http_transport import McpHttpSession

URI = "catalog://orders/open"
VERSION = "2025-11-25"
SESSION = "orders-watch"
RETRY_MS = 180


def event(cursor, **message):
    data = json.dumps({"jsonrpc": "2.0", **message}).encode()
    return b"id: " + cursor.encode() + b"\ndata: " + data + b"\n\n"


def updated(cursor, revision):
    return event(cursor, method="notifications/resources/updated", params={"uri": URI, "_meta": {"revision": revision}})


class CatalogPeer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def respond(self, status, body=b"", mime="application/json"):
        self.send_response(status)
        self.send_header("Mcp-Session-Id", SESSION)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = rpc.get("method", "reply")
        self.server.posts.append(method)
        if method == "initialize":
            result = {"protocolVersion": VERSION, "serverInfo": {"name": "catalog", "version": "1"},
                      "capabilities": {"resources": {"subscribe": True}}}
        elif self.headers.get("Mcp-Session-Id") != SESSION:
            return self.respond(404)
        elif method == "resources/subscribe" and rpc["params"]["uri"] == URI:
            self.server.subscribed.set()
            result = {}
        elif method == "resources/read" and rpc["params"]["uri"] == URI:
            result = {"contents": [{"uri": URI, "text": "two orders"}]}
        else:
            if method == "reply":
                self.server.replies.append((rpc.get("id"), rpc.get("result")))
            return self.respond(202)
        self.respond(200, json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": result}).encode())

    def do_GET(self):
        peer = self.server
        cursor = self.headers.get("Last-Event-ID")
        peer.gets.append(cursor)
        attempt = len(peer.gets)
        required = {"Mcp-Session-Id": SESSION, "MCP-Protocol-Version": VERSION,
                    "Authorization": "Bearer catalog-reader", "Accept": "text/event-stream"}
        if any(self.headers.get(key) != value for key, value in required.items()):
            return self.respond(403)
        if peer.terminal.is_set():
            peer.extra_get.set()
            return self.respond(410)
        if attempt == 1 and cursor is None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if peer.subscribed.wait(4):
                # Cut the connection after a complete JSON object but before its SSE frame delimiter.
                body = f"retry: {RETRY_MS}\n".encode() + updated("watch/one", 1) + updated("torn", 99).rstrip(b"\n")
                peer.sent_at = time.monotonic()
                self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
            self.close_connection = True
        elif cursor == "watch/one" and attempt == 2:
            peer.waited = time.monotonic() - peer.sent_at >= RETRY_MS / 1000
            self.close_connection = True  # The reconnect itself loses its transport before headers.
        elif cursor == "watch/one" and attempt == 3:
            peer.busy_at = time.monotonic()
            self.send_response(503)
            self.send_header("Retry-After", "1")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif cursor == "watch/one" and attempt == 4:
            peer.waited_for_service = time.monotonic() - peer.busy_at >= 1
            self.respond(200, updated("watch/two", 2) + event("watch/ping", id="catalog-ping", method="ping"),
                         "text/event-stream")
        elif cursor == "watch/ping":
            peer.terminal.set()
            self.respond(204)
        else:
            peer.extra_get.set()
            self.respond(410)


def observe():
    with ThreadingHTTPServer(("127.0.0.1", 0), CatalogPeer) as peer:
        peer.gets, peer.posts, peer.replies = [], [], []
        peer.subscribed, peer.terminal, peer.extra_get = (threading.Event() for _ in range(3))
        peer.waited = peer.waited_for_service = False
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        try:
            with McpHttpSession(f"http://127.0.0.1:{peer.server_port}/mcp", access_token="catalog-reader",
                                timeout_seconds=4) as client:
                client.request("resources/subscribe", {"uri": URI})
                if peer.terminal.wait(5):
                    peer.extra_get.wait(3 * RETRY_MS / 1000)
                value = client.request("resources/read", {"uri": URI})["contents"][0]["text"]
                revisions = [msg["params"]["_meta"]["revision"] for msg in client.server_notifications
                             if msg["method"] == "notifications/resources/updated" and msg["params"]["uri"] == URI]
            return {
                "revisions": revisions, "read": value, "gets": peer.gets, "posts": peer.posts, "replies": peer.replies,
                "respected_retry": peer.waited, "respected_retry_after": peer.waited_for_service,
                "stopped_at_204": peer.terminal.is_set() and not peer.extra_get.is_set(),
            }
        finally:
            peer.shutdown()


def verdict():
    try:
        observed = observe()
    except (OSError, McpProtocolError, KeyError, IndexError) as error:
        return {"passed": False, "observed": {"error": f"{type(error).__name__}: {error}"}}
    expected = {
        "revisions": [1, 2], "read": "two orders",
        "gets": [None, "watch/one", "watch/one", "watch/one", "watch/ping"],
        "posts": ["initialize", "notifications/initialized", "resources/subscribe", "reply", "resources/read"],
        "replies": [("catalog-ping", {})],
        "respected_retry": True, "respected_retry_after": True, "stopped_at_204": True,
    }
    return {"passed": observed == expected, "observed": observed}


def test_subscription_reconnect():
    result = verdict()
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    print(json.dumps(verdict()))
