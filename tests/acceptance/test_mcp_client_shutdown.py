"""Closing a hosted MCP session releases the peer's live streams and pending call."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_http_transport import McpHttpSession, _McpHttpHandler, encode_sse_jsonrpc


class HeldStreamPeer(_McpHttpHandler):
    def hold(self, name, payload=None):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if payload:
            event = encode_sse_jsonrpc(payload)
            self.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
        self.server.ready[name].set()
        self.connection.settimeout(0.2)
        while not self.server.release.is_set():
            try:
                if self.connection.recv(1) == b"":
                    self.server.eof[name].set()
                    break
            except TimeoutError:
                continue
            except OSError:
                break
        else:
            with suppress(OSError):
                self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True

    def do_GET(self):
        self.hold("get")

    def _write_rpc(self, payload, **options):
        text = _extract_text(payload.get("result") or {})
        if text in {"held", "pending"}:
            self.hold(text, payload if text == "held" else None)
        else:
            super()._write_rpc(payload, **options)


def observe():
    errors = []
    paths = ("get", "held", "pending")
    with ThreadingHTTPServer(("127.0.0.1", 0), HeldStreamPeer) as peer, ThreadPoolExecutor(2) as pool:
        peer.ready = {name: threading.Event() for name in paths}
        peer.eof = {name: threading.Event() for name in paths}
        peer.release = threading.Event()
        url = f"http://127.0.0.1:{peer.server_port}/mcp"
        server_thread = threading.Thread(target=peer.serve_forever, daemon=True)
        server_thread.start()
        client = McpHttpSession(url, timeout_seconds=8)

        def pending_call():
            try:
                client.call_tool("echo", {"text": "pending"})
            except McpProtocolError as error:
                return str(error)
            return "unexpected result"

        def close_twice():
            client.close()
            client.close()

        with patch.object(threading, "excepthook", lambda args: errors.append(args.exc_type.__name__)):
            try:
                client.start()
                completed_call = _extract_text(client.call_tool("echo", {"text": "held"}))
                caller = pool.submit(pending_call)
                ready = all(event.wait(2) for event in peer.ready.values())
                closer = pool.submit(close_twice)
                wait((closer, caller), timeout=2)
                observed = {
                    "ready": ready,
                    "completed_call": completed_call,
                    "close_returned": closer.done() and closer.exception() is None,
                    "caller_error": caller.result() if caller.done() else "still pending",
                    "eof": {name: event.wait(0.4) for name, event in peer.eof.items()},
                }
                with McpHttpSession(url, timeout_seconds=3, listen_event_stream=False) as replacement:
                    observed["replacement"] = _extract_text(replacement.call_tool("echo", {"text": "fresh"}))
            finally:
                peer.release.set()
                peer.shutdown()
                server_thread.join()
        observed["reader_errors"] = errors
    return observed


if __name__ == "__main__":
    observed = observe()
    passed = (
        observed["ready"] and observed["completed_call"] == "held" and observed["close_returned"]
        and "session is closed" in observed["caller_error"] and all(observed["eof"].values())
        and observed["replacement"] == "fresh" and not observed["reader_errors"]
    )
    print(json.dumps({"passed": passed, "observed": observed}))
