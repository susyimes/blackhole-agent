"""A chatty response stream cannot keep an MCP tool caller waiting indefinitely."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from http.server import ThreadingHTTPServer

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_http_transport import McpHttpSession, _McpHttpHandler, _running_http_fixture


class DeadlinePeer(_McpHttpHandler):
    def write_chunk(self, body):
        self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")

    def heartbeat_until_release(self):
        while not self.server.release.wait(0.03):
            self.write_chunk(b": heartbeat\n\n")

    def do_GET(self):
        self.server.resumes.append(self.headers.get("Last-Event-ID"))
        self.send_error(405)

    def _write_rpc(self, payload, **options):
        name = _extract_text(payload.get("result") or {})
        if name not in {"pending", "sibling", "fresh"}:
            return super()._write_rpc(payload, **options)
        self.server.calls.append(name)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            if name == "pending":
                self.write_chunk(b"id: accepted\ndata:\nretry: 0\n\n")
                self.server.started.set()
                self.heartbeat_until_release()
            self.write_chunk(b"data: " + json.dumps(payload).encode() + b"\n\n")
            if name == "sibling":
                self.heartbeat_until_release()
                self.write_chunk(b'data: {"jsonrpc":"2.0","method":"notifications/message"}\n\n')
            self.write_chunk(b"")
        except OSError:
            if name == "pending":
                self.server.disconnected.set()


def observe():
    peer = ThreadingHTTPServer(("127.0.0.1", 0), DeadlinePeer)
    peer.calls, peer.resumes = [], []
    peer.started, peer.release, peer.disconnected = (threading.Event() for _ in range(3))
    url = f"http://127.0.0.1:{peer.server_port}/mcp"
    with _running_http_fixture(peer), ThreadPoolExecutor(1) as pool, McpHttpSession(
        url, timeout_seconds=0.8, listen_event_stream=False,
    ) as client:
        def call(name):
            started_at = time.monotonic()
            try:
                return _extract_text(client.call_tool("echo", {"text": name}))
            except McpProtocolError as error:
                return str(error)
            finally:
                if name == "pending":
                    peer.elapsed = round(time.monotonic() - started_at, 3)

        pending = pool.submit(call, "pending")
        try:
            started = peer.started.wait(2)
            sibling = call("sibling")
            sibling_deadline = time.monotonic() + 1.0
            bounded = bool(wait([pending], timeout=1.8).done)
            disconnected = peer.disconnected.wait(0.35) if bounded else False
            time.sleep(max(0, sibling_deadline - time.monotonic()))
        finally:
            peer.release.set()
        result = pending.result(3)
        fresh = call("fresh")
        for _ in range(50):
            if client.server_notifications:
                break
            time.sleep(0.02)
        return {"started": started, "bounded": bounded, "disconnected": disconnected, "pending_result": result,
                "sibling": sibling, "fresh": fresh, "sibling_notification": bool(client.server_notifications),
                "posts": peer.calls, "resume_attempts": peer.resumes, "elapsed_seconds": peer.elapsed}


if __name__ == "__main__":
    observed = observe()
    passed = (all(observed[key] for key in ("started", "bounded", "disconnected", "sibling_notification"))
              and "timeout waiting for response" in observed["pending_result"]
              and 0.75 <= observed["elapsed_seconds"] <= 1.4
              and (observed["sibling"], observed["fresh"]) == ("sibling", "fresh")
              and observed["posts"] == ["pending", "sibling", "fresh"] and not observed["resume_attempts"])
    print(json.dumps({"passed": passed, "observed": observed}))
