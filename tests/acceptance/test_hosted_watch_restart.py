# replay-input: tests/acceptance/test_mcp_http_catalog_list_changed.py
# replay-input: tests/acceptance/test_mcp_http_sse_progress_cancel.py
"""Restart the catalog process on its original port while its subscriber is idle."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from runpy import run_path

from blackhole_agent import __file__ as package_file
from blackhole_agent import capability_service, mcp_capability_server
from blackhole_agent.file_guard import atomic_write_json
from blackhole_agent.mcp_client import McpProtocolError, extract_resource_updated
from blackhole_agent.mcp_http_transport import McpHttpSession, _running_http_fixture

SRC = Path(package_file).resolve().parents[1]
fixture = run_path(str(SRC.parent / "tests/acceptance/test_mcp_http_catalog_list_changed.py"))
CATALOG = "blackhole://capabilities"
ACTIVE = "capability.absorbed-text-reverser"
LATE = "capability.absorbed-late-reverser"


@contextmanager
def serving(root, port=0):
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve",
               "--root", str(root), "--port", str(port)]
    env = dict(os.environ, PYTHONPATH=str(SRC), BLACKHOLE_INVOCATION_TOKEN="")
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
            yield int(json.loads(ready.get(timeout=20))["listening"])
        finally:
            process.kill()
            process.wait(timeout=10)


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.025)
    return predicate()


def observe(seen):
    active, late = f"{CATALOG}/{ACTIVE}", f"{CATALOG}/{LATE}"
    with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
        root = fixture["_build_fixture_root"](Path(directory))
        ledger_path = root / "capabilities/ledger.json"
        ledger = json.loads(ledger_path.read_bytes())

        def publish(available):
            for entry in ledger["capabilities"].values():
                if available:
                    entry.pop("resource_quarantine", None)
                else:
                    entry["resource_quarantine"] = {"reason": "maintenance"}
            atomic_write_json(ledger_path, ledger)

        first = cleanup.enter_context(ExitStack())
        port = first.enter_context(serving(root))
        client = cleanup.enter_context(McpHttpSession(f"http://127.0.0.1:{port}/mcp", timeout_seconds=8))
        old_session = client.session_id
        client.request("resources/subscribe", {"uri": active})
        client.request("resources/subscribe", {"uri": CATALOG})
        client.request("resources/unsubscribe", {"uri": CATALOG})
        try:
            client.request("resources/subscribe", {"uri": late})
        except McpProtocolError as error:
            seen["missing_rejected"] = "-32002" in str(error)

        def updates():
            return list(extract_resource_updated(client.server_notifications))

        publish(False)
        wait_for(updates, 5)
        seen["before"] = updates()
        seen["available_before"] = json.loads(client.read_resource(active)["contents"][0]["text"])["available"]
        first.close()
        fixture["_write_tool"](root, "late-reverser")
        ledger["capabilities"][LATE] = fixture["_ledger_entry"](LATE, "new resource")
        publish(True)
        cleanup.enter_context(serving(root, port))
        # These are local observations. No foreground RPC can prompt the session to recover.
        seen["renewed_while_idle"] = wait_for(lambda: client.session_id != old_session and client.event_stream_open, 8)
        publish(False)
        wait_for(lambda: updates().count(active) >= 2, 3)
        publish(True)
        # The second change also orders all notifications from the first change on the same stream.
        wait_for(lambda: updates().count(active) >= 3, 3)
        seen["after"] = updates()[len(seen["before"]):]
        seen["available_after"] = json.loads(client.read_resource(active)["contents"][0]["text"])["available"]
        return (seen.get("missing_rejected") and seen["before"] == [active] and seen["after"] == [active, active]
                and seen["renewed_while_idle"] and seen["available_before"] is False and seen["available_after"] is True)


def verdict():
    seen = {}
    try:
        passed = bool(observe(seen))
    except Exception as error:
        seen["error"] = f"{type(error).__name__}: {error}"
        passed = False
    return {"passed": passed, "observed": seen}


def test_idle_watch_survives_restart():
    result = verdict()
    assert result["passed"], result["observed"]


def test_watch_recovers_before_its_first_event(tmp_path, monkeypatch):
    root = fixture["_build_fixture_root"](tmp_path)
    peer = capability_service.build_server(root, token="")
    url = f"http://127.0.0.1:{peer.server_port}/mcp"
    with _running_http_fixture(peer), McpHttpSession(url, timeout_seconds=8) as client:
        assert client.subscribe_resource(CATALOG) == {}
        read_body = peer.RequestHandlerClass._read_post_body
        failures = ["initialize", "resources/subscribe"]

        def recovering_server(handler):
            raw = read_body(handler)
            if raw and failures and json.loads(raw).get("method") == failures[0]:
                if failures.pop(0) == "initialize":
                    handler.close_connection = True
                else:
                    handler.send_error(503)
                return None
            return raw

        monkeypatch.setattr(peer.RequestHandlerClass, "_read_post_body", recovering_server)
        old = client.session_id
        assert fixture["_request"]("DELETE", url, headers={"Mcp-Session-Id": old})[0] == 200
        assert wait_for(lambda: client.session_id != old and client.event_stream_open, 8) and not failures
        fixture["_write_ledger"](root, {})
        assert wait_for(lambda: CATALOG in extract_resource_updated(client.server_notifications), 3)


def test_concurrent_reads_share_renewal_and_a_removed_resource_is_reported(tmp_path, monkeypatch):
    root = fixture["_build_fixture_root"](tmp_path)
    active = f"{CATALOG}/{ACTIVE}"
    entered, release = threading.Event(), threading.Event()
    attempts = []
    dispatch = mcp_capability_server.handle_http_rpc

    def receive(catalog, message, **kwargs):
        if message.get("method") == "resources/subscribe":
            uri = message["params"]["uri"]
            attempts.append(uri)
            if uri == active and not entered.is_set():
                entered.set()
                assert release.wait(8)
        return dispatch(catalog, message, **kwargs)

    monkeypatch.setattr(mcp_capability_server, "handle_http_rpc", receive)
    peer = capability_service.build_server(root, token="")
    url = f"http://127.0.0.1:{peer.server_port}/mcp"
    with _running_http_fixture(peer), McpHttpSession(url, listen_event_stream=False) as client, ThreadPoolExecutor(3) as pool:
        held = pool.submit(client.subscribe_resource, active)
        try:
            assert entered.wait(5)
            assert pool.submit(client.request, "ping").result(timeout=3) == {}
        finally:
            release.set()
        assert held.result(timeout=5) == client.subscribe_resource(CATALOG) == {}
        fixture["_write_ledger"](root, {})
        assert fixture["_request"]("DELETE", url, headers={"Mcp-Session-Id": client.session_id})[0] == 200
        reads = [pool.submit(client.read_resource, CATALOG) for _ in range(2)]
        assert all(json.loads(read.result(timeout=8)["contents"][0]["text"])["count"] == 0 for read in reads)
        assert Counter(attempts) == {active: 2, CATALOG: 2}
        assert set(client.subscription_errors) == {active} and "-32002" in client.subscription_errors[active]
        assert client.unsubscribe_resource(active) == {} and client.subscription_errors == {}


if __name__ == "__main__":
    print(json.dumps(verdict()))
