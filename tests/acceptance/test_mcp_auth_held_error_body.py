"""Exercise authorization while a live peer withholds its HTTP error body."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor, wait

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_http_auth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    UNLOCK_TOKEN,
    _ProtectedMcpHandler,
    _ProtectedMcpServer,
)
from blackhole_agent.mcp_http_transport import McpHttpSession


class HeldErrorPeer(_ProtectedMcpHandler):
    def end_headers(self):
        super().end_headers()
        if self.path == self.server.held_path and self.status_code == 401:
            self.server.headers_sent.set()
            self.server.release_body.wait(12)

    def send_response(self, code, message=None):
        self.status_code = code
        super().send_response(code, message)


def observe(held_path, secret):
    with _ProtectedMcpServer(("127.0.0.1", 0), HeldErrorPeer) as peer, ThreadPoolExecutor(1) as pool:
        peer.held_path = held_path
        peer.headers_sent = threading.Event()
        peer.release_body = threading.Event()
        worker = threading.Thread(target=peer.serve_forever, daemon=True)
        worker.start()

        def call():
            client = McpHttpSession(
                peer.mcp_url, timeout_seconds=10, listen_event_stream=False,
                client_id=DEFAULT_CLIENT_ID, client_secret=secret, authorize_on_401=bool(secret),
            )
            try:
                client.start()
                return _extract_text(client.call_tool("echo", {"text": "held-body"}))
            except McpProtocolError as error:
                if held_path == "/mcp":
                    return [error.status_code, peer.origin in error.www_authenticate]
                return [error.status_code, peer.origin + "/token" in str(error)]
            finally:
                client.kill()

        result = pool.submit(call)
        try:
            sent = peer.headers_sent.wait(5)
            finished_before_body = bool(wait([result], timeout=2).done)
            peer.release_body.set()
            return {"headers_sent": sent, "before_body": finished_before_body, "result": result.result(timeout=10)}
        finally:
            peer.release_body.set()
            peer.shutdown()
            worker.join()


if __name__ == "__main__":
    observed = {
        "challenge": observe("/mcp", ""),
        "authorized_tool": observe("/mcp", DEFAULT_CLIENT_SECRET),
        "token_refusal": observe("/token", "wrong-test-secret"),
    }
    expected = {"challenge": [401, True], "authorized_tool": f"held-body|{UNLOCK_TOKEN}", "token_refusal": [401, True]}
    passed = all(row == {"headers_sent": True, "before_body": True, "result": expected[key]}
                 for key, row in observed.items())
    print(json.dumps({"passed": passed, "observed": observed}))
