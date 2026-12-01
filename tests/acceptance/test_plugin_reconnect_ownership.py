"""Exercise overlapping recovery and shutdown against a real HTTP plugin."""

import json
from collections import UserDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.server import ThreadingHTTPServer
from threading import Barrier, Event

from blackhole_agent.mcp_client import McpProtocolError
from blackhole_agent.mcp_handshake_isolation import McpPluginSpec, connect_mcp_plane
from blackhole_agent.mcp_http_transport import _McpHttpHandler, _running_http_fixture


class Peer(_McpHttpHandler):
    def do_POST(self):
        message = json.loads(self._read_body())
        if message.get("method") == "initialize":
            self.server.starts.append(self.path)
            if self.path == "/plugin" and not self.server.release.is_set():
                self.server.opening.set()
                if not self.server.release.wait(10):
                    self.close_connection = True
                    return
        elif message.get("method") == "tools/call":
            text = message["params"]["arguments"]["text"]
            self.server.calls.append(text)
            if text == "disconnect":
                self.close_connection = True
                return
        with suppress(ConnectionError):  # Closing the plane interrupts the held HTTP request.
            self._dispatch_post(message)


class DelayedArguments(UserDict):
    """Let the caller finish producing its input after the original session retires."""

    def __iter__(self):
        self.entered.set()
        if not self.release.wait(15):
            raise RuntimeError("test did not release the pending caller")
        return super().__iter__()


def observe():
    peer = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
    peer.starts, peer.calls = [], []
    peer.opening, peer.release = Event(), Event()
    peer.release.set()
    specs = [McpPluginSpec(name, url=f"http://127.0.0.1:{peer.server_port}/{name}", timeout_seconds=6)
             for name in ("plugin", "sibling")]
    with _running_http_fixture(peer, before_shutdown=peer.release.set), connect_mcp_plane(specs) as plane:
        def call(name, arguments):
            try:
                return plane.call_tool(name, "echo", arguments)["content"][0]["text"]
            except McpProtocolError as error:
                return str(error)

        args = DelayedArguments(text="old")
        args.entered, args.release = Event(), Event()
        together = Barrier(5, timeout=8)

        def reconnect():
            together.wait()
            return plane.reconnect_plugin("plugin", max_attempts=1)["ok"]

        with ThreadPoolExecutor(5) as pool:
            old_call = pool.submit(call, "plugin", args)
            try:
                parked = args.entered.wait(6)
                call("plugin", {"text": "disconnect"})
                isolated = plane.isolated_names
                peer.release.clear()
                waiters = [pool.submit(reconnect) for _ in range(4)]
                together.wait()
                opening = peer.opening.wait(6)
                sibling = call("sibling", {"text": "while recovering"})
                peer.release.set()
                restored = [task.result(timeout=8) for task in waiters]
            finally:
                args.release.set()
                peer.release.set()
            stale_error = old_call.result(timeout=8)
            catalog = plane.advertised_tools("plugin")
            fresh = call("plugin", {"text": "after recovery"})
            replacements = peer.starts.count("/plugin") - 1

            call("plugin", {"text": "disconnect"})
            peer.opening.clear()
            peer.release.clear()
            last = pool.submit(plane.reconnect_plugin, "plugin", max_attempts=1)
            try:
                closing = peer.opening.wait(6)
                plane.close()
            finally:
                peer.release.set()
            closed_recovery = last.result(timeout=8)["ok"]
            starts_at_close = len(peer.starts)
            reopened = plane.reconnect_plugin("plugin", max_attempts=1)["ok"]
            live_after_close = plane.live_names

    passed = (parked and isolated == ("plugin",) and opening and all(restored) and replacements == 1
              and sibling == "while recovering" and peer.starts.count("/sibling") == 1
              and "closed" in stale_error.lower() and "echo" in catalog and fresh == "after recovery"
              and peer.calls == ["disconnect", "while recovering", "after recovery", "disconnect"]
              and closing and not closed_recovery and not reopened and not live_after_close
              and starts_at_close == len(peer.starts))
    return {"passed": passed, "observed": {
        "replacements": replacements, "reconnect_results": restored,
        "sibling": sibling, "retired_call": stale_error, "catalog": catalog, "fresh_call": fresh,
        "peer_calls": peer.calls, "close_overlap": closing, "closed_recovery": closed_recovery,
        "reopened": reopened, "live_after_close": live_after_close,
    }}


if __name__ == "__main__":
    print(json.dumps(observe()))
