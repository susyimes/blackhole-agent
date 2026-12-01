"""A stateful peer can discard its session table without stranding live callers."""

import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_handshake_isolation import McpPluginSpec, connect_mcp_plane
from blackhole_agent.mcp_http_transport import McpHttpSession, _McpHttpHandler, _running_http_fixture


class RestartingPeer(_McpHttpHandler):
    offer_post_sse = False

    def _dispatch_post(self, message):
        peer, method = self.server, message["method"]
        session = self.headers.get("Mcp-Session-Id")
        version = self.headers.get("MCP-Protocol-Version")
        if method == "initialize":
            peer.initializes.append((session, version))
            if session or version:
                return self.send_error(400)
            peer.session = f"session-{len(peer.initializes)}"
            result = {"protocolVersion": "2025-03-26", "serverInfo": {"name": "stateful-peer"}}
            return self._write_rpc({"jsonrpc": "2.0", "id": message["id"], "result": result}, session=peer.session)
        text = message.get("params", {}).get("arguments", {}).get("text")
        if text:
            peer.posts.append((text, session))
        if session != peer.session or text == "refused":
            if text in ("alpha", "beta"):
                peer.stale.wait(timeout=5)
            return self.send_error(404)
        if method == "notifications/initialized":
            peer.ready.append(session)
        if text:
            peer.executions.append(text)
        if text == "ambiguous":
            body = b"id: committed\nretry: 0\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        super()._dispatch_post(message)

    def do_GET(self):
        session, cursor = self.headers.get("Mcp-Session-Id"), self.headers.get("Last-Event-ID")
        self.server.gets.append((session, cursor))
        if cursor or session != self.server.session:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", "0")
        self.end_headers()


def observe():
    peer = ThreadingHTTPServer(("127.0.0.1", 0), RestartingPeer)
    peer.initializes, peer.ready, peer.posts, peer.executions, peer.gets = [], [], [], [], []
    peer.session, peer.stale = None, threading.Barrier(2)
    spec = McpPluginSpec("hosted", url=f"http://127.0.0.1:{peer.server_port}/mcp", timeout_seconds=8)
    with _running_http_fixture(peer), connect_mcp_plane([spec]) as plane, ThreadPoolExecutor(2) as pool:
        def call(text):
            try:
                return _extract_text(plane.call_tool("hosted", "echo", {"text": text}))
            except McpProtocolError as error:
                return error.status_code or str(error)

        before = call("before")
        peer.session = None  # Simulate losing the peer's in-memory session table.
        recovered = list(pool.map(call, ("alpha", "beta")))
        ambiguous = call("ambiguous")
        followup = call("followup")
        refused = call("refused")
        return {
            "results": [before, recovered, ambiguous, followup, refused],
            "initializes": peer.initializes, "ready": peer.ready, "gets": peer.gets,
            "posts": sorted(peer.posts), "attempts": Counter(text for text, _ in peer.posts),
            "executions": sorted(peer.executions), "live": plane.live_names,
        }


def test_replacement_and_close_release_reconnects_waiting_for_headers():
    class HeldGet(RestartingPeer):
        def do_GET(self):
            session = self.headers["Mcp-Session-Id"]
            cursor = self.headers.get("Last-Event-ID")
            self.server.gets.append((session, cursor))
            if cursor is None:
                body = f"id: watch/{session}\nretry: 0\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            waiting, released = self.server.connections[session]
            waiting.set()
            self.connection.settimeout(4)
            try:
                if not self.connection.recv(1):
                    released.set()
            except ConnectionError:
                released.set()
            except TimeoutError:
                pass
            self.close_connection = True

    peer = ThreadingHTTPServer(("127.0.0.1", 0), HeldGet)
    peer.session, peer.initializes, peer.ready, peer.gets = None, [], [], []
    peer.connections = {key: (threading.Event(), threading.Event()) for key in ("session-1", "session-2")}
    first_waiting, first_released = peer.connections["session-1"]
    second_waiting, second_released = peer.connections["session-2"]
    with _running_http_fixture(peer):
        with McpHttpSession(f"http://127.0.0.1:{peer.server_port}/mcp", timeout_seconds=5) as client:
            assert first_waiting.wait(3)
            peer.session = None
            assert client.request("ping") == {}
            assert first_released.wait(2)
            assert second_waiting.wait(3)
        assert second_released.wait(2)
    assert peer.gets == [("session-1", None), ("session-1", "watch/session-1"),
                         ("session-2", None), ("session-2", "watch/session-2")]


if __name__ == "__main__":
    observed = observe()
    passed = (
        observed["results"] == ["before", ["alpha", "beta"], 404, "followup", 404]
        and observed["initializes"] == [(None, None)] * 3
        and observed["ready"] == ["session-1", "session-2", "session-3"]
        and observed["gets"] == [("session-1", None), ("session-2", None),
                                 ("session-2", "committed"), ("session-3", None)]
        and observed["attempts"] == {"before": 1, "alpha": 2, "beta": 2, "ambiguous": 1, "followup": 1, "refused": 2}
        and observed["executions"] == ["alpha", "ambiguous", "before", "beta", "followup"]
        and observed["live"] == ("hosted",)
    )
    print(json.dumps({"passed": passed, "observed": observed}))
