"""A hosted MCP peer needs a reply before ending its chunked POST stream."""

import json
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from blackhole_agent.mcp_client import McpProtocolError
from blackhole_agent.mcp_http_transport import McpHttpSession


class HostedPeer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def write_chunk(self, body):
        self.wfile.write(f"{len(body):X}\r\n".encode() + body + b"\r\n")
        self.wfile.flush()

    def stream(self, *messages):
        for message in messages:
            body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode()
            event = b"data: " + body + b"\r\n\r\n"
            split = event.find("票".encode()) + 1
            for part in (event[:split], event[split:-3], event[-3:]):
                if part:
                    self.write_chunk(part)

    def headers_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def do_GET(self):
        self.headers_sse()
        self.stream({"method": "notifications/message", "params": {"level": "info", "data": "票 GET"}})
        self.write_chunk(b"")

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method, ident = message.get("method"), message.get("id")
        if method == "tools/call":
            self.headers_sse()
            progress = {"progressToken": message["params"]["_meta"]["progressToken"], "progress": 1, "message": "票 POST"}
            self.stream({"method": "notifications/progress", "params": progress}, {"method": "ping", "id": ident})
            if self.server.replied.wait(2):
                self.stream({"id": ident, "result": {"content": [{"type": "text", "text": "票 issued"}]}})
                if self.server.followup.wait(4):
                    try:
                        self.stream({"method": "notifications/message", "params": {"level": "info", "data": "票 OPEN"}})
                        self.server.delivered.set()
                    except OSError:
                        return
            with suppress(OSError):
                self.write_chunk(b"")
            return
        if method is None and message.get("result") == {} and self.headers.get("Mcp-Session-Id") == "ticket-session":
            self.server.replied.set()
        if method == "ping" and self.server.replied.is_set():
            self.server.followup.set()
        result = {"protocolVersion": "2025-03-26", "serverInfo": {"name": "ticket-peer"}, "capabilities": {}}
        body = json.dumps({"jsonrpc": "2.0", "id": ident, "result": result if method == "initialize" else {}}).encode()
        if ident is None or method is None:
            body = b""
        self.send_response(200 if body else 202)
        self.send_header("Content-Type", "application/json")
        self.send_header("Mcp-Session-Id", "ticket-session")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def observe():
    with ThreadingHTTPServer(("127.0.0.1", 0), HostedPeer) as peer:
        peer.replied = threading.Event()
        peer.followup = threading.Event()
        peer.delivered = threading.Event()
        worker = threading.Thread(target=peer.serve_forever, daemon=True)
        worker.start()
        try:
            with McpHttpSession(f"http://127.0.0.1:{peer.server_port}/mcp", timeout_seconds=3) as client:
                try:
                    result = client.request("tools/call", {
                        "name": "issue_ticket", "arguments": {}, "_meta": {"progressToken": "ticket"},
                    })["content"][0]["text"]
                    client.request("ping")
                except (KeyError, McpProtocolError, TypeError, OSError) as exc:
                    result = type(exc).__name__
                deadline = time.monotonic() + 1.5
                progress, datas = "", []
                while time.monotonic() < deadline:
                    progress, datas = "", []
                    for row in list(client.server_notifications):
                        params = row.get("params") if isinstance(row.get("params"), dict) else {}
                        if row.get("method") == "notifications/progress":
                            progress = str(params.get("message") or "")
                        elif row.get("method") == "notifications/message":
                            datas.append(str(params.get("data") or ""))
                    if "票 OPEN" in datas and "票 GET" in datas:
                        break
                    time.sleep(0.02)
            return {
                "reply_before_eof": peer.replied.is_set(), "followup": peer.followup.is_set(),
                "delivered": peer.delivered.is_set(), "ticket": result, "progress": progress,
                "get": "票 GET" if "票 GET" in datas else "", "open": "票 OPEN" if "票 OPEN" in datas else "",
            }
        finally:
            peer.shutdown()
            worker.join()


if __name__ == "__main__":
    observed = observe()
    expected = {
        "reply_before_eof": True, "followup": True, "delivered": True, "ticket": "票 issued",
        "progress": "票 POST", "get": "票 GET", "open": "票 OPEN",
    }
    print(json.dumps({"passed": observed == expected, "observed": observed}))
