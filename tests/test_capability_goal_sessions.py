"""Unit tests for durable, interactive, cancellable goal sessions."""

from __future__ import annotations

import json
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError

import pytest

from blackhole_agent.capability_service import InvocationError, build_server, load_invocable_capabilities
from blackhole_agent.capability_sessions import (
    SessionManager,
    external_state_keys,
    plan_goal_with_elicitation,
)
from blackhole_agent.invocation_artifacts import artifacts_root

_REVERSER = (
    "import json, sys\n"
    "state = json.load(sys.stdin)\n"
    "print(json.dumps({'reversed_text': state['raw_text'][::-1]}))\n"
)

_SHOUTER = (
    "import json, sys\n"
    "state = json.load(sys.stdin)\n"
    "print(json.dumps({'loud_text': state['reversed_text'].upper()}))\n"
)

_SLEEPER = """import json, os, sys, time
from pathlib import Path
effects = Path(os.environ['BLACKHOLE_EFFECT_DIR'])
(effects / (json.load(sys.stdin)['start_token'] + '-ready')).touch()
while not (effects / 'release').exists():
    time.sleep(0.02)
(effects / 'done').touch()
print(json.dumps({'marker_done': True}))
"""


def _write_tool(root: Path, slug: str, source: str, requires: list, provides: list) -> None:
    tool_dir = root / "capabilities" / "absorbed" / slug
    tool_dir.mkdir(parents=True)
    (tool_dir / "tool.py").write_text(source, encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "slug": slug,
        "name": f"fixture {slug}",
        "command": ["python", "tool.py"],
        "requires": requires,
        "provides": provides,
        "cases": [
            {
                "input": {key: value for key in requires},
                "expect": {key: "x" for key in provides},
            }
            for value in ("ab", "cd")
        ],
    }
    (tool_dir / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")


def _ledger_entry(capability_id: str) -> dict:
    return {
        "id": capability_id,
        "name": capability_id,
        "kind": "python",
        "entry": "blackhole_agent.capability_absorption:demo_absorbed_steps",
        "proof_command": "uv run python -c \"pass\"",
        "dependencies": [],
        "behavior_paths": [],
        "capability_delta": "",
        "tags": [],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "last_proved_at": "2026-01-01T00:00:00Z",
        "last_proof_exit_code": 0,
    }


def _fixture_root(base: Path, *, with_sleeper: bool = False) -> Path:
    root = base / "repo"
    _write_tool(root, "text-reverser", _REVERSER, ["raw_text"], ["reversed_text"])
    _write_tool(root, "loud-shouter", _SHOUTER, ["reversed_text"], ["loud_text"])
    ids = ["capability.absorbed-text-reverser", "capability.absorbed-loud-shouter"]
    if with_sleeper:
        _write_tool(root, "slow-marker", _SLEEPER, ["start_token"], ["marker_done"])
        ids.append("capability.absorbed-slow-marker")
    (root / "capabilities").mkdir(parents=True, exist_ok=True)
    (root / "capabilities" / "ledger.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "updated_at": "",
                "capabilities": {cid: _ledger_entry(cid) for cid in ids},
            }
        ),
        encoding="utf-8",
    )
    return root


def _request(method: str, url: str, payload: dict | None = None) -> tuple[int, object]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urlrequest.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


@pytest.fixture()
def server(tmp_path: Path):
    root = _fixture_root(tmp_path, with_sleeper=True)
    httpd = build_server(root, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=10)


def _wait_status(base: str, session_id: str, wanted: set[str], timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        status, body = _request("GET", f"{base}/sessions/{session_id}")
        assert status == 200
        if body["session"]["status"] in wanted:
            return body["session"]
        assert time.monotonic() < deadline, f"session stuck at {body['session']['status']}"
        time.sleep(0.1)


# -- elicitation planner ----------------------------------------------------


@pytest.fixture
def invocable(tmp_path: Path):
    return load_invocable_capabilities(_fixture_root(tmp_path))


def test_planner_elicits_minimal_external_key(invocable) -> None:
    planned = plan_goal_with_elicitation(invocable, set(), ["loud_text"])
    assert planned is not None
    assert planned["program"] == [
        "capability.absorbed-text-reverser",
        "capability.absorbed-loud-shouter",
    ]
    assert planned["elicited_keys"] == ["raw_text"]
    assert planned["key_consumers"] == {"raw_text": "capability.absorbed-text-reverser"}


def test_planner_prefers_fewer_inputs_within_step_limit(invocable) -> None:
    invocable["manual"] = {"requires": ["transcript"], "provides": ["loud_text"]}
    planned = plan_goal_with_elicitation(invocable, {"raw_text"}, ["loud_text"])
    assert planned is not None
    assert planned["elicited_keys"] == []
    assert planned["program"] == ["capability.absorbed-text-reverser", "capability.absorbed-loud-shouter"]
    limited = plan_goal_with_elicitation(invocable, {"raw_text"}, ["loud_text"], max_steps=1)
    assert limited == {
        "program": ["manual"], "elicited_keys": ["transcript"], "key_consumers": {"transcript": "manual"},
    }
    assert plan_goal_with_elicitation(invocable, {"raw_text"}, ["loud_text"], max_steps=1, max_elicited=0) is None


def test_planner_reaches_a_missing_input_despite_unrelated_tools() -> None:
    catalog = {f"tag_{i}": {"requires": [], "provides": [f"tag_{i}"]} for i in range(16)}
    catalog.update({
        "split": {"requires": ["source"], "provides": ["prefix", "suffix"]},
        "join": {"requires": ["prefix", "suffix"], "provides": ["assembled"]},
        "cycle": {"requires": ["assembled"], "provides": ["prefix"]},
    })
    assert plan_goal_with_elicitation(catalog, set(), ["assembled"]) == {
        "program": ["split", "join"], "elicited_keys": ["source"], "key_consumers": {"source": "split"},
    }
    assert plan_goal_with_elicitation(catalog, set(), ["assembled"], max_elicited=0) is None


def test_planner_elicits_goal_key_directly(invocable) -> None:
    planned = plan_goal_with_elicitation(invocable, set(), ["raw_text"])
    assert planned is not None
    assert planned["program"] == []
    assert planned["elicited_keys"] == ["raw_text"]
    assert planned["key_consumers"] == {"raw_text": "goal"}


def test_planner_honest_unsolvable_beyond_elicitation(invocable) -> None:
    assert plan_goal_with_elicitation(invocable, set(), ["no_such_key"]) is None


def test_external_state_keys_excludes_provided(invocable) -> None:
    assert external_state_keys(invocable) == {"raw_text"}


# -- session lifecycle over HTTP --------------------------------------------

_HEALER = (
    "import json, sys\n"
    "state = json.load(sys.stdin)\n"
    "print(json.dumps({'healed_text': state['raw_text'][::-1]}))\n"
)


def _write_healable_tool(root: Path) -> str:
    tool_dir = root / "capabilities" / "absorbed" / "heal-reverser"
    tool_dir.mkdir(parents=True)
    (tool_dir / "tool.py").write_text(_HEALER, encoding="utf-8")
    (tool_dir / "absorption.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "slug": "heal-reverser",
                "name": "fixture heal-reverser",
                "command": ["python", "tool.py"],
                "requires": ["raw_text"],
                "provides": ["healed_text"],
                "cases": [
                    {"input": {"raw_text": "ab"}, "expect": {"healed_text": "ba"}},
                    {"input": {"raw_text": "cd"}, "expect": {"healed_text": "dc"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    capability_id = "capability.absorbed-heal-reverser"
    ledger_path = root / "capabilities" / "ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["capabilities"][capability_id] = _ledger_entry(capability_id)
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    return capability_id


def _quarantine(root: Path, capability_id: str) -> None:
    from blackhole_agent.capability_service import record_resource_quarantine

    record_resource_quarantine(
        root, capability_id, {"resource": "memory", "reason": "fixture violation", "limit_bytes": 1}
    )


def test_session_heals_quarantined_blocker(server) -> None:
    root, base = server
    capability_id = _write_healable_tool(root)
    _quarantine(root, capability_id)
    status, created = _request(
        "POST",
        f"{base}/sessions",
        {"initial_state": {"raw_text": "abc"}, "goal": ["healed_text"]},
    )
    assert status == 200
    final = _wait_status(base, created["session"]["session_id"], {"solved"})
    assert final["outcome"] == {"healed_text": "cba"}
    assert final["healing"] == [
        {
            "capability_id": capability_id,
            "reinstated": True,
            "case_count": 2,
            "cases_pass": True,
        }
    ]
    assert "healed" in [transition["kind"] for transition in final["transitions"]]
    ledger = json.loads((root / "capabilities" / "ledger.json").read_text(encoding="utf-8"))
    assert "resource_quarantine" not in ledger["capabilities"][capability_id]


def test_session_unhealable_blocker_stays_quarantined(server) -> None:
    root, base = server
    capability_id = "capability.absorbed-text-reverser"
    # The fixture's frozen cases expect "x" while the tool reverses, so its
    # supervised re-proof genuinely fails.
    _quarantine(root, capability_id)
    status, created = _request(
        "POST",
        f"{base}/sessions",
        {"initial_state": {"raw_text": "abc"}, "goal": ["reversed_text"]},
    )
    assert status == 200
    session = created["session"]
    # Healing failed, so the plane falls back to the healthy plan: the goal
    # key is honestly elicited from the client instead of faking a solve.
    assert session["status"] == "awaiting_input"
    assert session["pending_keys"] == ["reversed_text"]
    assert session["healing"][0]["capability_id"] == capability_id
    assert session["healing"][0]["reinstated"] is False
    ledger = json.loads((root / "capabilities" / "ledger.json").read_text(encoding="utf-8"))
    assert "resource_quarantine" in ledger["capabilities"][capability_id]


def test_session_heals_mid_execution_quarantine(server) -> None:
    root, base = server
    hold_source = (
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "state = json.load(sys.stdin)\n"
        "effects = Path(os.environ['BLACKHOLE_EFFECT_DIR'])\n"
        "(effects / 'ready.txt').touch()\n"
        "while not (effects / 'release.txt').exists():\n"
        "    time.sleep(0.05)\n"
        "print(json.dumps({'raw_text': state['start_text']}))\n"
    )
    _write_tool(root, "tainter", hold_source, ["start_text"], ["raw_text"])
    capability_id = _write_healable_tool(root)
    ledger_path = root / "capabilities" / "ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["capabilities"]["capability.absorbed-tainter"] = _ledger_entry(
        "capability.absorbed-tainter"
    )
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    status, created = _request(
        "POST",
        f"{base}/sessions",
        {
            "initial_state": {"start_text": "abc"},
            "goal": ["healed_text"],
        },
    )
    assert status == 200
    effects = artifacts_root(root)
    deadline = time.monotonic() + 10
    while (ready := next(effects.glob("*/ready.txt"), None)) is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready is not None, "hold step never started"
    try:
        _quarantine(root, capability_id)
    finally:
        ready.with_name("release.txt").touch()
    final = _wait_status(base, created["session"]["session_id"], {"solved"})
    assert final["outcome"] == {"healed_text": "cba"}
    assert final["healing"][-1]["capability_id"] == capability_id
    assert final["healing"][-1]["reinstated"] is True


def test_session_elicits_then_solves(server) -> None:
    _, base = server
    status, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    assert status == 200
    session = created["session"]
    assert session["status"] == "awaiting_input"
    assert session["pending_keys"] == ["raw_text"]
    assert session["steps"] == []

    status, answered = _request(
        "POST", f"{base}/sessions/{session['session_id']}/input", {"input": {"raw_text": "blackhole"}}
    )
    assert status == 200
    assert answered["session"]["status"] == "running"

    final = _wait_status(base, session["session_id"], {"solved"})
    assert final["outcome"] == {"loud_text": "ELOHKCALB"}
    assert final["plan"] == ["capability.absorbed-text-reverser", "capability.absorbed-loud-shouter"]
    assert final["plan_digest"]
    kinds = [t["kind"] for t in final["transitions"]]
    assert kinds == ["created", "elicited", "input_accepted", "planned", "step_completed", "step_completed", "solved"]


def test_session_solves_immediately_when_state_complete(server) -> None:
    _, base = server
    status, created = _request(
        "POST", f"{base}/sessions", {"initial_state": {"raw_text": "blackhole"}, "goal": ["loud_text"]}
    )
    assert status == 200
    session = created["session"]
    assert session["status"] == "running"
    final = _wait_status(base, session["session_id"], {"solved"})
    assert final["outcome"] == {"loud_text": "ELOHKCALB"}


def test_session_unsolvable_is_honest(server) -> None:
    _, base = server
    status, created = _request(
        "POST", f"{base}/sessions", {"initial_state": {}, "goal": ["no_such_key"]}
    )
    assert status == 200
    assert created["session"]["status"] == "unsolvable"
    assert created["session"]["plan"] is None


def test_session_input_validation_is_strict(server) -> None:
    _, base = server
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session_id = created["session"]["session_id"]
    status, body = _request(
        "POST", f"{base}/sessions/{session_id}/input", {"input": {"wrong_key": "x"}}
    )
    assert status == 422
    assert body["ok"] is False
    status, body = _request(
        "POST",
        f"{base}/sessions/{session_id}/input",
        {"input": {"raw_text": "x", "surprise": "y"}},
    )
    assert status == 422
    assert body["ok"] is False


def test_session_input_rejected_when_not_awaiting(server) -> None:
    _, base = server
    _, created = _request(
        "POST", f"{base}/sessions", {"initial_state": {"raw_text": "x"}, "goal": ["loud_text"]}
    )
    session_id = created["session"]["session_id"]
    _wait_status(base, session_id, {"solved"})
    status, body = _request(
        "POST", f"{base}/sessions/{session_id}/input", {"input": {"raw_text": "y"}}
    )
    assert status == 409
    assert body["ok"] is False


def test_unknown_session_is_404(server) -> None:
    _, base = server
    status, body = _request("GET", f"{base}/sessions/deadbeef")
    assert status == 404
    status, body = _request("DELETE", f"{base}/sessions/deadbeef")
    assert status == 404


def test_cancel_awaiting_session(server) -> None:
    _, base = server
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session_id = created["session"]["session_id"]
    status, body = _request("DELETE", f"{base}/sessions/{session_id}")
    assert status == 200
    assert body["session"]["status"] == "cancelled"
    status, body = _request("DELETE", f"{base}/sessions/{session_id}")
    assert status == 409


def test_cancel_running_session_kills_tool_tree(server) -> None:
    root, base = server
    status, created = _request(
        "POST", f"{base}/sessions", {"initial_state": {"start_token": "go"}, "goal": ["marker_done"]},
    )
    assert status == 200
    session_id = created["session"]["session_id"]
    assert created["session"]["status"] == "running"
    effects = artifacts_root(root)
    deadline = time.monotonic() + 10
    while (ready := next(effects.glob("*/go-ready"), None)) is None and time.monotonic() < deadline:
        time.sleep(0.03)
    assert ready is not None
    status, body = _request("DELETE", f"{base}/sessions/{session_id}")
    assert status == 200
    final = _wait_status(base, session_id, {"cancelled"}, timeout=15)
    kinds = [t["kind"] for t in final["transitions"]]
    assert "cancel_requested" in kinds and kinds[-1] == "cancelled"
    ready.with_name("release").touch()
    time.sleep(0.3)
    assert not ready.with_name("done").exists()


def test_session_listing(server) -> None:
    _, base = server
    _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    status, listing = _request("GET", f"{base}/sessions")
    assert status == 200
    assert listing["count"] == 1
    assert listing["sessions"][0]["status"] == "awaiting_input"


def test_sessions_survive_restart(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    httpd = build_server(root, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session_id = created["session"]["session_id"]
    digest_before = created["session"]["session_digest"]
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=10)

    httpd2 = build_server(root, port=0)
    thread2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
    thread2.start()
    base2 = f"http://127.0.0.1:{httpd2.server_address[1]}"
    try:
        status, body = _request("GET", f"{base2}/sessions/{session_id}")
        assert status == 200
        assert body["session"]["status"] == "awaiting_input"
        assert body["session"]["session_digest"] == digest_before
        _request("POST", f"{base2}/sessions/{session_id}/input", {"input": {"raw_text": "blackhole"}})
        final = _wait_status(base2, session_id, {"solved"})
        assert final["outcome"] == {"loud_text": "ELOHKCALB"}
    finally:
        httpd2.shutdown()
        httpd2.server_close()
        thread2.join(timeout=10)


def test_interrupted_session_resumes_after_restart(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    manager = SessionManager(root)
    # Seed a pre-lease checkpoint with no live worker. The HTTP acceptance
    # probe separately kills a real owning process after this same boundary.
    record = manager.create_session({}, ["loud_text"])["session"]
    record.update(status="running", pending_keys=[], initial_state={"raw_text": "blackhole"})
    record["state"]["raw_text"] = "blackhole"
    record["steps"].append(
        {
            "capability_id": "capability.absorbed-text-reverser",
            "input": {"raw_text": "blackhole"},
            "output": {"reversed_text": "elohkcalb"},
            "response_digest": "deadbeef",
        }
    )
    record["state"]["reversed_text"] = "elohkcalb"
    manager._persist(record)
    recovered = manager.recover()
    assert recovered == [record["session_id"]]
    reloaded = manager.get_session(record["session_id"])["session"]
    assert reloaded["status"] == "interrupted"

    httpd = build_server(root, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, body = _request("POST", f"{base}/sessions/{record['session_id']}/resume", {"input": {}})
        assert status == 200
        final = _wait_status(base, record["session_id"], {"solved"})
        assert final["outcome"] == {"loud_text": "ELOHKCALB"}
        assert len(final["steps"]) == 2  # persisted step + resumed step
        assert final["steps"][0]["response_digest"] == "deadbeef"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


def test_resume_rejected_when_not_interrupted(server) -> None:
    _, base = server
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session_id = created["session"]["session_id"]
    status, body = _request("POST", f"{base}/sessions/{session_id}/resume", {"input": {}})
    assert status == 409
    assert body["ok"] is False


def test_session_event_stream_requires_accept_and_known_id(server) -> None:
    _, base = server
    status, body = _request("GET", f"{base}/sessions/missing-session/events")
    assert status == 404
    assert body["ok"] is False
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session_id = created["session"]["session_id"]
    status, body = _request("GET", f"{base}/sessions/{session_id}/events")
    assert status == 406
    assert body["error"] == "session_get_events_requires_event_stream"


def test_session_event_stream_elicits_then_solves(server) -> None:
    _, base = server
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session = created["session"]
    url = f"{base}/sessions/{session['session_id']}"
    req = urlrequest.Request(url + "/events", headers={"Accept": "text/event-stream"})
    with urlrequest.urlopen(req, timeout=10) as stream:
        snapshots = (json.loads(line[5:]) for line in stream if line.startswith(b"data:"))
        waiting = next(snapshots)
        assert waiting["status"] == "awaiting_input" and waiting["pending_keys"] == ["raw_text"]
        status, _ = _request("POST", url + "/input", {"input": {"raw_text": "blackhole"}})
        assert status == 200
        remaining = list(snapshots)  # The terminal event closes the HTTP body.
    assert remaining[-1]["status"] == "solved"
    assert remaining[-1]["outcome"] == {"loud_text": "ELOHKCALB"}
    assert [row["seq"] for frame in [waiting, *remaining] for row in frame["transitions"]] == list(range(7))


def test_session_stream_rejects_invalid_and_foreign_cursors(server) -> None:
    _, base = server
    _, created = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    session_id = created["session"]["session_id"]
    _, other = _request("POST", f"{base}/sessions", {"initial_state": {}, "goal": ["loud_text"]})
    for cursor, status in (("bad", 400), (f"{session_id}:-1", 400), (f"{session_id}:200", 409),
                           (other["session"]["session_id"] + ":0", 409)):
        req = urlrequest.Request(f"{base}/sessions/{session_id}/events", headers={
            "Accept": "text/event-stream", "Last-Event-ID": cursor,
        })
        with pytest.raises(HTTPError) as rejected:
            urlrequest.urlopen(req, timeout=5)
        assert rejected.value.code == status
        rejected.value.close()


def test_console_reconnects_after_partial_event(server) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    _, base = server
    cursors = []
    committed_id = None

    def drop_first_stream(route):
        nonlocal committed_id
        cursor = route.request.headers.get("last-event-id")
        cursors.append(cursor)
        if len(cursors) > 1:
            route.continue_()
            return
        req = urlrequest.Request(route.request.url, headers={"Accept": "text/event-stream"})
        with urlrequest.urlopen(req, timeout=8) as reply:
            frame = bytearray()
            for line in reply:
                frame.extend(line)
                if line.startswith(b"id:"):
                    committed_id = line[3:].strip().decode()
                if not line.strip():
                    break
        # End the response in the middle of the next frame, before dispatch.
        frame.extend(b"id: partial\nevent: session\ndata: {")
        route.fulfill(content_type="text/event-stream", body=bytes(frame))

    with playwright.sync_playwright() as driver:
        engine = driver.chromium
        bundled = engine.executable_path
        launch = {"executable_path": bundled} if Path(bundled).is_file() else {"channel": "chrome"}
        with closing(engine.launch(**launch)) as browser:
            page = browser.new_page()
            page.route("**/sessions/*/events", drop_first_stream)
            page.goto(base + "/console")
            page.locator("#session-goal").fill("loud_text")
            with page.expect_request(lambda req: req.url.endswith("/events") and "last-event-id" in req.headers) as retry:
                page.get_by_role("button", name="create session").click()
            assert retry.value.headers["last-event-id"] == committed_id
            page.locator("#session-input").fill(json.dumps({"raw_text": "blackhole"}))
            page.get_by_role("button", name="supply input").click()
            page.wait_for_function("document.querySelector('#session-events').textContent.includes('ELOHKCALB')")
            rendered = json.loads(page.locator("#session-events").text_content())
    _, saved = _request("GET", f"{base}/sessions/{rendered['session_id']}")
    assert committed_id and cursors == [None, committed_id]
    assert rendered["transitions"] == saved["session"]["transitions"]
    assert len(rendered["transitions"]) == 7 and rendered["outcome"] == {"loud_text": "ELOHKCALB"}


def test_console_html_drives_session_elicitation(tmp_path: Path) -> None:
    from blackhole_agent.capability_console import console_html

    root = _fixture_root(tmp_path)
    page = console_html(root)
    assert "function createSession()" in page
    assert "function supplySessionInput()" in page
    assert "function watchSessionEvents()" in page
    assert 'postJSON("/sessions"' in page
    assert "text/event-stream" in page
    assert "/events" in page


def test_manager_rejects_malformed_requests(tmp_path: Path) -> None:
    root = _fixture_root(tmp_path)
    manager = SessionManager(root)
    with pytest.raises(InvocationError):
        manager.create_session([], ["loud_text"])
    with pytest.raises(InvocationError):
        manager.create_session({}, [])
    with pytest.raises(InvocationError):
        manager.create_session({}, ["loud_text", "  "])
