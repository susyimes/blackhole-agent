"""Deliver a public push after its event disappears and the intake process restarts."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import requests

from blackhole_agent.github_growth import GitHubEventsClient, run_intake_once


# Selected fields from the actual octocat/Hello-World comparison below.
REPO = "octocat/Hello-World"
BASE = "553c2077f0edc3d5dc5d17262f6aa498e69d6f8e"
MIDDLE = "762941318ee16e59dabbacb1b4049eec22f0d303"
HEAD = "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"
TIP_SUBJECT = "Merge pull request #6 from Spaceghost/patch-1"
COMPARE = f"https://github.com/{REPO}/compare/{BASE}...{HEAD}"
COMPARISON = {"base_commit": {"sha": BASE}, "status": "ahead", "commits": [
    {"sha": MIDDLE, "commit": {"message": "New line at end of file. --Signed off by Spaceghost"}},
    {"sha": HEAD, "commit": {"message": TIP_SUBJECT + "\n\nNew line at end of file."}},
]}


class Peer(BaseHTTPRequestHandler):
    def do_GET(self):
        peer = self.server
        if self.path.split("?")[0] == f"/repos/{REPO}/events":
            status, data = 200, peer.events
        else:
            path = self.path.removeprefix(f"/repos/{REPO}/compare/")
            if path == f"{BASE}...{HEAD}":
                status, data = peer.status, COMPARISON
            elif path == f"{BASE}...{MIDDLE}":
                status, data = 200, COMPARISON  # Mismatched head for this event.
            else:
                status, data = 404, {}
            peer.compares.append([path, status])
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, *_):
        pass


def poll(directory, endpoint, reader):
    with requests.Session() as session:
        session.trust_env = False
        github = GitHubEventsClient(session=session, api_base_url=endpoint, token=reader)
        run_intake_once(repos=[REPO], client=github, output_dir=directory, repo_path=directory,
                        topics=["signed off"], proposal_mode="heuristic")


def observe(root):
    push = {"id": "push", "type": "PushEvent", "public": True, "created_at": datetime.now(timezone.utc).isoformat(),
            "payload": {"ref": "refs/heads/main", "before": BASE, "head": HEAD}}
    release = {**push, "id": "release", "type": "ReleaseEvent", "payload": {"release": {"tag_name": "v1"}}}
    mismatch = {**push, "id": "mismatch", "payload": {**push["payload"], "head": MIDDLE}}
    inline = {**push, "id": "inline", "payload": {**push["payload"], "commits": [{"sha": HEAD, "message": "inline subject"}]}}
    reports, requests_by_poll = [], []
    with HTTPServer(("127.0.0.1", 0), Peer) as peer:
        Thread(target=peer.serve_forever, daemon=True).start()
        try:
            for reader, rows, status in [("one", [push, release], 503), ("two", [], 200),
                                         ("one", [mismatch, inline], 200), ("one", [push, mismatch, inline], 200)]:
                peer.events, peer.status, peer.compares = rows, status, []
                subprocess.run([sys.executable, __file__, str(root), f"http://127.0.0.1:{peer.server_port}", reader],
                               cwd=root, check=True, timeout=25)
                reports.append(json.loads((root / "latest.json").read_bytes()))
                requests_by_poll.append(peer.compares)
        finally:
            peer.shutdown()
    ids = [sorted(item["item_id"] for item in report["items"]) for report in reports]
    recovered = {item["item_id"]: item for item in reports[2]["items"]}
    item = recovered.get("push", {})
    links = [url for lesson in json.loads((root / "memory.json").read_bytes())["lessons"]
             for url in lesson["evidence_urls"]]
    observed = {"published": ids, "compare_requests": requests_by_poll, "recovered": item,
                "mismatched_summary": recovered.get("mismatch", {}).get("summary"), "lessons_for_range": links.count(COMPARE)}
    passed = (ids == [["release"], [], ["inline", "mismatch", "push"], []]
              and requests_by_poll == [[[f"{BASE}...{HEAD}", 503]], [],
                                        [[f"{BASE}...{HEAD}", 200], [f"{BASE}...{MIDDLE}", 200]], []]
              and item.get("summary") == f"{REPO}: push to main: {TIP_SUBJECT}" and item.get("source_url") == COMPARE
              and item.get("relevance_reason") == "matched topics: signed off" and links.count(COMPARE) == 1
              and observed["mismatched_summary"] == f"{REPO}: push to main")
    return {"passed": passed, "observed": observed}


def test_push_comparison_delivery(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 4:
        poll(Path(sys.argv[1]), *sys.argv[2:])
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
