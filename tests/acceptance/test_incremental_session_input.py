# replay-input: tests/acceptance/test_capability_goal_sessions.py
# replay-input: capabilities/absorbed/eta-eta-render-string
# replay-input: capabilities/ledger.json
"""Submit a template and its data through independent HTTP services, then count real renders."""

import json
import runpy
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import blackhole_agent


def observe(root, seen):
    checkout = Path(blackhole_agent.__file__).resolve().parents[2]
    http = runpy.run_path(str(checkout / "tests/acceptance/test_capability_goal_sessions.py"))
    request, server = http["request"], http["server"]
    tool = Path("capabilities/absorbed/eta-eta-render-string")
    shutil.copytree(checkout / tool, root / tool)
    shutil.copyfile(checkout / "capabilities/ledger.json", root / "capabilities/ledger.json")
    goal = ["eta_render_string_output"]
    template = {"arg0": "Ticket <%= it.id %> for <%= it.name %>"}
    data = {"arg1": {"name": "Nia", "id": 27}}

    def create(port):
        status, session = request(port, "POST", "/sessions", {"initial_state": {}, "goal": goal})
        assert status == 200 and session["pending_keys"] == ["arg0", "arg1"]
        return "/sessions/" + session["session_id"]

    def submit(port, path, fields):
        return request(port, "POST", path + "/input", {"partial": True, "input": fields})

    def race(path, submissions):
        barrier = Barrier(len(submissions))

        def send(pair):
            barrier.wait(timeout=10)
            return submit(pair[0], path, pair[1])[0]

        with ThreadPoolExecutor(len(submissions)) as pool:
            return list(pool.map(send, submissions))

    def rendered(port, path):
        session = http["until"](lambda: request(port, "GET", path)[1], lambda s: s["status"] != "running", 20)
        assert session["status"] == "solved", session.get("error") or session["status"]
        return session.get("outcome"), [t["detail"]["keys"] for t in session["transitions"]
                                        if t["kind"] == "input_accepted"]

    def calls(port):
        body = {"initial_state": template | data, "goal": goal, "dry_run": True}
        code, preview = request(port, "POST", "/solve", body)
        assert code == 200 and preview["dry_run"] and preview["steps"] == []
        return preview["plan_evidence"]["ranking"][0]["steps"][0]["recorded_invocations"]

    with server(root) as (writer, _):
        path = create(writer)
        seen["strict_http"] = request(writer, "POST", path + "/input", {"input": data})[0]
        code, result = submit(writer, path, data)
        seen["first_answer"] = {"http": code, "pending": result.get("pending_keys"), "error": result.get("error")}
        if code != 200:
            return False

    with server(root) as (left, _), server(root) as (right, _):
        code, restored = request(left, "GET", path)
        seen["after_restart"] = [restored["status"], restored["pending_keys"], restored["state"], calls(left)]
        assert code == 200 and seen["after_restart"] == ["awaiting_input", ["arg0"], data, 0]
        code, replay = submit(right, path, {"arg1": {"id": 27, "name": "Nia"}})
        assert code == 200 and replay["transitions"] == restored["transitions"]
        seen["conflict_http"] = submit(right, path, {**template, "arg1": {"id": 99}})[0]
        seen["unknown_http"] = submit(left, path, {**template, "extra": None})[0]
        assert request(right, "GET", path)[1] == restored
        seen["overlapping_submissions"] = race(path, [(left, template), (right, template | data)])
        seen["first_result"], seen["accepted_fields"] = rendered(left, path)
        code, replay = submit(right, path, template | data)
        assert code == 200 and replay["outcome"] == seen["first_result"]
        assert submit(right, path, {"arg0": "replacement"})[0] == 409
        seen["first_render_count"] = calls(right)

        other = create(right)
        seen["disjoint_submissions"] = race(other, [(left, template), (right, {"arg1": {"id": 8, "name": "Lin"}})])
        seen["second_result"], _ = rendered(right, other)
        seen["total_renders"] = calls(left)
    return (seen["strict_http"] == seen["unknown_http"] == 422 and seen["conflict_http"] == 409
            and seen["overlapping_submissions"] == seen["disjoint_submissions"] == [200, 200]
            and seen["accepted_fields"] == [["arg1"], ["arg0"]]
            and seen["first_result"] == {goal[0]: "Ticket 27 for Nia"} and seen["first_render_count"] == 1
            and seen["second_result"] == {goal[0]: "Ticket 8 for Lin"} and seen["total_renders"] == 2)


if __name__ == "__main__":
    observed = {}
    try:
        with tempfile.TemporaryDirectory() as directory:
            passed = observe(Path(directory), observed)
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}, sort_keys=True))
