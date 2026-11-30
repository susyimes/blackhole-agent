"""Diagnose four distinct wire failures through the live hosted plugin plane."""

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from threading import Event

from blackhole_agent.mcp_client import McpProtocolError, _extract_text
from blackhole_agent.mcp_handshake_isolation import McpPluginSpec, connect_mcp_plane
from blackhole_agent.mcp_http_transport import McpHttpSession, _McpHttpHandler, _running_http_fixture


class FaultPeer(_McpHttpHandler):
    def do_POST(self):
        message = json.loads(self._read_body())
        if self.path == "/drop":
            self.close_connection = True
        elif self.path == "/hold":
            self.server.held.set()
            self.server.release.wait(15)
        elif message.get("params", {}).get("arguments") == {"text": "invalid"}:
            self.wfile.write(b"invalid HTTP status\r\n\r\n")
            self.close_connection = True
        else:
            self._dispatch_post(message)


def failure(call):
    try:
        call()
    except McpProtocolError as error:
        return [getattr(error, "kind", None), getattr(error, "operation", None), str(error)]
    return [None, None, "request unexpectedly succeeded"]


def observe():
    peer = ThreadingHTTPServer(("127.0.0.1", 0), FaultPeer)
    peer.held, peer.release = Event(), Event()
    origin = f"http://127.0.0.1:{peer.server_port}"
    with socket.socket() as offline, _running_http_fixture(peer, before_shutdown=peer.release.set):
        offline.bind(("127.0.0.1", 0))
        with ThreadPoolExecutor(3) as pool:
            def initialize(path):
                url = origin + path if path.startswith("/") else path
                with McpHttpSession(url, timeout_seconds=2 if path == "/hold" else 8):
                    pass

            paths = (f"http://127.0.0.1:{offline.getsockname()[1]}/mcp", "/drop", "/hold")
            observed = dict(zip(("refused", "drop", "hold"), pool.map(lambda path: failure(lambda: initialize(path)), paths)))
        specs = [McpPluginSpec(name, url=origin + "/" + name, timeout_seconds=8) for name in ("broken", "sibling")]
        with connect_mcp_plane(specs) as plane:
            observed.update(held=peer.held.is_set(),
                            tool_error=failure(lambda: plane.call_tool("broken", "echo", {"text": "invalid"})),
                            isolated=plane.isolated_error("broken"), live=plane.live_names,
                            echo=_extract_text(plane.call_tool("sibling", "echo", {"text": "still serving"})))
    return observed


if __name__ == "__main__":
    observed = observe()
    kinds = {"refused": "connection_refused", "drop": "connection_closed", "hold": "timeout"}
    passed = (all(observed[key][:2] == [kind, "initialize"] for key, kind in kinds.items())
              and observed["tool_error"][:2] == ["invalid_http", "tools/call"] and observed["held"]
              and observed["isolated"].startswith("MCP HTTP tools/call: invalid HTTP response")
              and (observed["live"], observed["echo"]) == (("sibling",), "still serving"))
    print(json.dumps({"passed": passed, "observed": observed}))
