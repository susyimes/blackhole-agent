"""An accepted tool call survives a dropped response stream without a second POST."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from blackhole_agent.mcp_client import McpProtocolError
from blackhole_agent.mcp_http_transport import McpHttpSession


class Peer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def send_body(self, kind, body=b"", status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Mcp-Session-Id", "issue-session")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method, ident = rpc["method"], rpc.get("id")
        if method == "tools/call":
            name = rpc["params"]["arguments"]["name"]
            self.server.executed.append(name)
            self.server.overlap.wait(3)
            self.server.checkpoints[name] = (ident, time.monotonic())
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in (b"id: ", name.encode() + b"\r", b"\ndata:\r\nretry: 200\r\n\r\nid: unfinished\n"):
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.close_connection = True
        elif ident is None:
            self.send_body("application/json", status=202)
        else:
            result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "ticket-peer"}, "capabilities": {}}
            self.send_body("application/json", json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}).encode())

    def do_GET(self):
        cursor = self.headers.get("Last-Event-ID")
        session = self.headers.get("Mcp-Session-Id")
        version = self.headers.get("MCP-Protocol-Version")
        auth = self.headers.get("Authorization")
        checkpoint = self.server.checkpoints.get(cursor)
        waited = bool(checkpoint and time.monotonic() - checkpoint[1] >= 0.19)
        self.server.resumes.append((cursor, session, version, auth, waited))
        if not checkpoint or session != "issue-session" or version != "2025-11-25" or auth != "Bearer test" or not waited:
            self.send_body("text/plain", status=400)
            return
        result = {"jsonrpc": "2.0", "id": checkpoint[0], "result": {"content": [{"type": "text", "text": f"票 {cursor}"}]}}
        self.send_body("text/event-stream", b"data: " + json.dumps(result, ensure_ascii=False).encode() + b"\n\n")


def observe():
    names = ("alpha", "beta")
    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer, ThreadPoolExecutor(2) as pool:
        peer.executed, peer.resumes, peer.checkpoints = [], [], {}
        peer.overlap = threading.Barrier(2)
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        try:
            with McpHttpSession(f"http://127.0.0.1:{peer.server_port}/mcp", timeout_seconds=3,
                                listen_event_stream=False, access_token="test") as client:
                def issue(name):
                    try:
                        return client.call_tool("issue", {"name": name})["content"][0]["text"]
                    except McpProtocolError as error:
                        return str(error)

                results = list(pool.map(issue, names))
            return {"results": results, "executed": sorted(peer.executed), "resumes": sorted(peer.resumes, key=repr)}
        finally:
            peer.shutdown()


if __name__ == "__main__":
    observed = observe()
    expected = {
        "results": ["票 alpha", "票 beta"], "executed": ["alpha", "beta"],
        "resumes": [(name, "issue-session", "2025-11-25", "Bearer test", True) for name in ("alpha", "beta")],
    }
    print(json.dumps({"passed": observed == expected, "observed": observed}))
