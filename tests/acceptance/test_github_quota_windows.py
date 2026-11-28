"""Count requests at a GitHub peer and releases delivered by restarted intake processes."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from blackhole_agent import github_growth as growth


START = datetime(2026, 6, 1, tzinfo=timezone.utc)
REPOS = ["demo/alpha", "demo/beta"]


def release(name, second):
    return {"id": name, "type": "ReleaseEvent", "created_at": (START + timedelta(seconds=second)).isoformat(),
            "payload": {"release": {"tag_name": name}}}


class Peer(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        route = "search" if path == "/search/repositories" else path.split("/")[-2]
        self.server.reads.append(route)
        status, headers = self.server.replies.get(route, (200, {}))
        if route == "search":
            body = {"items": [{"full_name": repo} for repo in REPOS], "total_count": 2}
        else:
            body = [entry for at, target, entry in self.server.releases if at <= self.server.second and target == route]
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(json.dumps(body if status == 200 else {}).encode())

    def log_message(self, *_):
        pass


def poll(root, url, second, mode):
    with requests.Session() as session, patch.object(growth, "datetime", wraps=datetime) as clock:
        clock.now.return_value = START + timedelta(seconds=int(second))
        session.trust_env = False
        client = growth.GitHubEventsClient(session=session, api_base_url=url)
        explicit = {"explicit": REPOS, "mixed": ["demo/alpha"], "discover": []}[mode]
        search = growth.GitHubTrendConfig(query="different query" if mode == "mixed" else "")
        try:
            report = growth.run_intake_once(
                repos=explicit, client=client, output_dir=root, repo_path=root,
                trend_config=None if mode == "explicit" else search, proposal_mode="heuristic",
            )
        except RuntimeError as error:
            return {"error": str(error), "releases": []}
        digest = json.loads(report.json_path.read_bytes())
        return {"releases": [row["item_id"] for row in digest["items"] if row["event_kind"] == "ReleaseEvent"]}


def primary(bucket, end):
    return {"X-RateLimit-Resource": bucket, "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": int(START.timestamp()) + end}


def observe(root):
    all_reads = ["search", "alpha", "beta"]
    core = (403, primary("core", 7200))
    search = (403, primary("search", 8000))
    cases = [
        # elapsed seconds, mode, peer responses, expected peer reads, expected deliveries
        (0, "discover", {}, all_reads, []),
        (10, "discover", {"alpha": core, "beta": core}, ["search", "alpha"], []),
        (7199, "discover", {"alpha": core, "beta": core}, ["search"], []),
        (7200, "discover", {"search": search}, all_reads, ["v1"]),
        (7201, "discover", {"search": search}, ["alpha", "beta"], ["v2"]),
        (8000, "explicit", {"alpha": (429, {"Retry-After": 4000})}, ["alpha"], []),
        (11999, "discover", {}, [], []),
        (12000, "discover", {}, all_reads, ["v3"]),
        (12001, "discover", {}, all_reads, []),
        (12002, "explicit", {"alpha": (403, {})}, ["alpha"], []),
        (12003, "explicit", {}, ["alpha", "beta"], ["v4"]),
        (12004, "discover", {"alpha": (200, primary("core", 13000))}, ["search", "alpha"], ["v5"]),
        (13000, "discover", {}, all_reads, ["v6"]),
        (13001, "mixed", {"search": (403, primary("search", 13100))}, ["search", "alpha"], ["v7"]),
        (13002, "mixed", {}, ["alpha"], []),
        (13100, "discover", {"alpha": (403, {**primary("core", 14500), "Retry-After": 60})}, ["search", "alpha"], []),
        (13159, "discover", {}, [], []),
        (13160, "discover", {}, ["search"], []),
        (14500, "discover", {}, all_reads, ["v8"]),
    ]
    observed, passed = [], True
    with HTTPServer(("127.0.0.1", 0), Peer) as peer:
        peer.releases = [(t, repo, release(name, t)) for name, repo, t in (
            ("v1", "beta", 20), ("v2", "alpha", 7201), ("v3", "alpha", 8100),
            ("v4", "beta", 12003), ("v5", "alpha", 12004), ("v6", "beta", 12004), ("v7", "alpha", 13001),
            ("v8", "beta", 13101),
        )]
        thread = Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        try:
            for second, mode, replies, reads, releases in cases:
                peer.second, peer.replies, peer.reads = second, replies, []
                run = subprocess.run(
                    [sys.executable, __file__, str(root), f"http://127.0.0.1:{peer.server_port}", str(second), mode],
                    capture_output=True, text=True, check=True, timeout=20,
                )
                result = json.loads(run.stdout)
                observed.append({"second": second, "reads": peer.reads, **result})
                passed &= peer.reads == reads and result["releases"] == releases
                passed &= ("error" in result) == (second in (8000, 12002))
        finally:
            peer.shutdown()
            thread.join()
    return {"passed": passed, "observed": observed}


def test_quota_windows(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 5:
        print(json.dumps(poll(Path(sys.argv[1]), *sys.argv[2:])))
    else:
        with TemporaryDirectory() as tmp:
            print(json.dumps(observe(Path(tmp))))
