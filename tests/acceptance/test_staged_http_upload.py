"""A POST client waits for the service to authorize and admit its upload."""

import json
import socket
import threading
from http.client import parse_headers
from pathlib import Path
from tempfile import TemporaryDirectory

from blackhole_agent.capability_service import MAX_BODY_BYTES, build_server

TOKEN = "staged-upload-fixture"
BODY = b'{"initial_state":{"ticket":"ready"},"goal":["ticket"]}'


def exchange(port, *, path="/solve", token=TOKEN, size=len(BODY), expect="100-continue", truncate=False):
    with socket.create_connection(("127.0.0.1", port), timeout=1.5) as sock, sock.makefile("rb") as wire:
        authorization = f"Authorization: Bearer {token}\r\n" if token else ""
        sock.sendall((
            f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Expect: {expect}\r\nContent-Length: {size}\r\n{authorization}\r\n"
        ).encode("ascii"))
        statuses = []
        try:
            while (line := wire.readline()):
                version, code, _reason = line.decode("ascii").split(" ", 2)
                headers = parse_headers(wire)
                statuses.append(int(code))
                if code == "100":
                    sock.sendall(BODY)
                    if truncate:
                        sock.shutdown(socket.SHUT_WR)
                    continue
                body = json.loads(wire.read(int(headers["Content-Length"])))
                challenge = headers.get("WWW-Authenticate", "").startswith("Bearer")
                return [statuses, version, headers.get("Connection"), challenge,
                        body.get("outcome", {}).get("ticket") or body.get("error")]
        except (OSError, ValueError, TypeError) as exc:
            return [statuses, type(exc).__name__]
        return [statuses, "closed"]


def observe():
    with TemporaryDirectory() as scratch, build_server(Path(scratch), token=TOKEN) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cases = {
                "missing_token": ({"path": "/mcp", "token": ""}, [401], True, "authorization_required"),
                "wrong_token": ({"token": "wrong"}, [403], False, "authorization_rejected"),
                "unknown_path": ({"path": "/missing"}, [404], False, "unknown path: /missing"),
                "oversized": ({"size": MAX_BODY_BYTES + 1}, [400], False, "missing or oversized body"),
                "invalid_length": ({"size": "+100"}, [400], False, "invalid Content-Length"),
                "unsupported": ({"expect": "unsupported"}, [417], False, "unsupported expectation"),
                "truncated": ({"size": len(BODY) + 1, "truncate": True}, [100, 400], False, "incomplete body"),
                "admitted": ({}, [100, 200], False, "ready"),
            }
            observed = {name: exchange(server.server_port, **options) for name, (options, *_) in cases.items()}
            expected = {
                name: [statuses, "HTTP/1.1", "close", challenge, result]
                for name, (_, statuses, challenge, result) in cases.items()
            }
            return {"passed": observed == expected, "observed": observed}
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    print(json.dumps(observe()))
