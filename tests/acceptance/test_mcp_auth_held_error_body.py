"""Exercise authorization refusal and token rotation against a live OAuth/MCP peer."""

import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_http_auth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    UNLOCK_TOKEN,
    _ProtectedMcpHandler,
    _ProtectedMcpServer,
)
from blackhole_agent.mcp_handshake_isolation import McpPluginSpec, connect_mcp_plane
from blackhole_agent.mcp_http_transport import McpHttpSession, _running_http_fixture


class HeldErrorPeer(_ProtectedMcpHandler):
    def end_headers(self):
        super().end_headers()
        if self.path == self.server.held_path and self.status_code == 401:
            self.server.headers_sent.set()
            self.server.release_body.wait(12)

    def send_response(self, code, message=None):
        self.status_code = code
        super().send_response(code, message)


def observe_held_error(held_path, secret):
    peer = _ProtectedMcpServer(("127.0.0.1", 0), HeldErrorPeer)
    peer.held_path = held_path
    peer.headers_sent, peer.release_body = threading.Event(), threading.Event()
    with _running_http_fixture(peer, before_shutdown=peer.release_body.set), ThreadPoolExecutor(1) as pool:
        def call():
            try:
                with McpHttpSession(peer.mcp_url, timeout_seconds=10, listen_event_stream=False,
                                    client_id=DEFAULT_CLIENT_ID, client_secret=secret,
                                    authorize_on_401=bool(secret)) as client:
                    return _extract_text(client.call_tool("echo", {"text": "held-body"}))
            except McpProtocolError as error:
                if held_path == "/mcp":
                    return [error.status_code, peer.origin in error.www_authenticate]
                return [error.status_code, peer.origin + "/token" in str(error)]

        result = pool.submit(call)
        sent = peer.headers_sent.wait(5)
        finished_before_body = bool(wait([result], timeout=2).done)
        peer.release_body.set()
        return {"headers_sent": sent, "before_body": finished_before_body, "result": result.result(timeout=10)}


class RotatingPeer(_ProtectedMcpHandler):
    def do_POST(self):
        peer = self.server
        if self.path == "/token":
            peer.exchanges.append(1)
            return self._token()
        message = json.loads(self._read_body())
        name = message.get("params", {}).get("arguments", {}).get("text")
        if name:
            peer.posts.append((name, message["id"], self.headers.get("Mcp-Session-Id")))
        if not self._bearer_ok() or peer.phase == "refuse":
            if not peer.phase:
                return self._challenge()
            if peer.barrier and self.headers.get("Authorization") == f"Bearer {peer.revoked}":
                peer.refused.append(peer.phase)
                peer.barrier.wait(timeout=5)
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if message["method"] == "initialize":
            peer.initializations.append(1)
        if name:
            peer.executions.append(name)
        self._dispatch_post(message)


def observe_rotation():
    peer = _ProtectedMcpServer(("127.0.0.1", 0), RotatingPeer)
    peer.phase = peer.barrier = peer.revoked = None
    peer.posts, peer.executions, peer.exchanges, peer.refused, peer.initializations = [], [], [], [], []
    spec = McpPluginSpec("hosted", url=peer.mcp_url, timeout_seconds=8, authorize_on_401=True,
                         client_id=DEFAULT_CLIENT_ID, client_secret=DEFAULT_CLIENT_SECRET)
    with (_running_http_fixture(peer), connect_mcp_plane([spec], isolate_dead=True) as plane,
          ThreadPoolExecutor(2) as pool):
        def call(name):
            try:
                return _extract_text(plane.call_tool("hosted", "echo", {"text": name}))
            except McpProtocolError as error:
                return error.status_code or str(error)

        def rotate(phase, *names):
            peer.phase, peer.barrier = phase, threading.Barrier(len(names))
            with peer.lock:
                peer.revoked = next(iter(peer.tokens), peer.revoked)
                peer.tokens.clear()
            results = list(pool.map(call, names))
            peer.barrier = None
            return results

        before = call("before")
        recovered = rotate("recover", "alpha", "beta")
        after = call("after")
        rejected = rotate("refuse", "gamma", "delta")
    attempts = Counter(name for name, _, _ in peer.posts)
    sessions = {session for _, _, session in peer.posts}
    return {"before": before, "recovered": recovered, "after": after, "rejected": rejected,
            "exchanges": len(peer.exchanges), "initializations": len(peer.initializations),
            "refusals": dict(Counter(peer.refused)), "attempts": dict(attempts),
            "same_ids_and_session": len(set(peer.posts)) == len(attempts) and len(sessions) == 1 and None not in sessions,
            "executions": sorted(peer.executions)}


if __name__ == "__main__":
    observed = {
        "challenge": observe_held_error("/mcp", ""),
        "authorized_tool": observe_held_error("/mcp", DEFAULT_CLIENT_SECRET),
        "token_refusal": observe_held_error("/token", "wrong-test-secret"),
    }
    expected = {"challenge": [401, True], "authorized_tool": f"held-body|{UNLOCK_TOKEN}", "token_refusal": [401, True]}
    passed = all(row == {"headers_sent": True, "before_body": True, "result": expected[key]}
                 for key, row in observed.items())
    observed["rotation"] = observe_rotation()
    passed = passed and observed["rotation"] == {
        "before": "before", "recovered": ["alpha", "beta"], "after": "after",
        "rejected": [401, 401], "exchanges": 3, "initializations": 1,
        "refusals": {"recover": 2, "refuse": 2}, "attempts": {"before": 1, "alpha": 2, "beta": 2, "after": 1,
                                                           "gamma": 2, "delta": 2},
        "same_ids_and_session": True, "executions": ["after", "alpha", "before", "beta"],
    }
    print(json.dumps({"passed": passed, "observed": observed}))
