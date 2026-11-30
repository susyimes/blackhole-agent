"""A hosted plugin stops an active job when the plugin plane cancels it."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer

from blackhole_agent.mcp_client import McpProtocolError, _extract_text, is_mcp_cancelled
from blackhole_agent.mcp_handshake_isolation import McpPluginSpec, connect_mcp_plane
from blackhole_agent.mcp_http_transport import _McpHttpHandler, _running_http_fixture


class WorkPeer(_McpHttpHandler):
    def _dispatch_post(self, message):
        peer = self.server
        method = message.get("method")
        if method == "notifications/cancelled":
            peer.cancels.append((message["params"]["requestId"], self.headers.get("Mcp-Session-Id")))
            if peer.cancels[-1] == peer.active:
                peer.cancel_delay = time.monotonic() - peer.started_at
                peer.cancel.set()
            self._accepted(peer.active[1])
            return
        if method == "tools/call":
            name = message["params"]["arguments"]["text"]
            peer.calls.append(name)
            if name == "sibling":
                peer.sibling_while_active = peer.started.is_set() and not peer.stopped.is_set()
            if name == "slow":
                peer.active = message["id"], self.headers.get("Mcp-Session-Id")
                peer.started_at = time.monotonic()
                peer.started.set()
                # Do real work until notified, even if the requester disconnects.
                while not (peer.cancel.is_set() or peer.release.wait(0.01)):
                    peer.work_units += 1
                peer.stopped.set()
                self.close_connection = True
                return
        super()._dispatch_post(message)


def observe():
    peer = ThreadingHTTPServer(("127.0.0.1", 0), WorkPeer)
    peer.started, peer.cancel, peer.release, peer.stopped = (threading.Event() for _ in range(4))
    peer.active, peer.cancels, peer.calls, peer.work_units = None, [], [], 0
    peer.cancel_delay, peer.sibling_while_active = None, False
    spec = McpPluginSpec("hosted", url=f"http://127.0.0.1:{peer.server_port}/mcp", timeout_seconds=4)
    with _running_http_fixture(peer, before_shutdown=peer.release.set), connect_mcp_plane([spec]) as plane:
        def call(text, **options):
            try:
                return _extract_text(plane.call_tool("hosted", "echo", {"text": text}, **options))
            except McpProtocolError as error:
                return {"cancelled": is_mcp_cancelled(error), "error": str(error)}

        with ThreadPoolExecutor(1) as pool:
            early = call("fast", cancel_after=0.8)
            pending = pool.submit(call, "slow", cancel_after=0.8)
            started = peer.started.wait(1.3)
            sibling = call("sibling")
            cancelled = pending.result(timeout=5)
            stopped = peer.stopped.wait(0.3)
            count = peer.work_units
            followup = call("followup")
            time.sleep(0.06)
        return {"early": early, "started": started, "sibling": sibling, "result": cancelled,
                "stopped": stopped and peer.work_units == count, "work_units": count, "followup": followup,
                "active": peer.active, "cancels": peer.cancels, "calls": peer.calls, "live": plane.live_names,
                "cancel_delay": peer.cancel_delay, "sibling_while_active": peer.sibling_while_active}


if __name__ == "__main__":
    result = observe()
    passed = (result["early"] == "fast" and result["started"] and result["stopped"] and result["work_units"] > 0
              and result["sibling"] == "sibling" and result["followup"] == "followup" and result["live"] == ("hosted",)
              and isinstance(result["result"], dict) and result["result"]["cancelled"]
              and result["active"][1] and result["cancels"] == [result["active"]]
              and result["cancel_delay"] < 2 and result["sibling_while_active"]
              and result["calls"] == ["fast", "slow", "sibling", "followup"])
    print(json.dumps({"passed": passed, "observed": result}))
