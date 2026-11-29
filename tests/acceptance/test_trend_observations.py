"""Observe published proposals and learned lessons while five watched projects stand still."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

import requests

from blackhole_agent.github_growth import GitHubEventsClient, GitHubTrendConfig, run_intake_once


REPOS = [f"catalog/project-{i}" for i in range(5)]
DESCRIPTION = "Checks application logs for personal data"
EDIT = DESCRIPTION + " and previews redactions"
# Each row gives the first project's state, release availability, and expected digest items.
SCANS = [
    ("discovery", 100, DESCRIPTION, False, ["RepositoryTrend"] * 5),
    ("quiet", 100, DESCRIPTION, False, []),
    ("release", 100, DESCRIPTION, True, ["ReleaseEvent"]),
    ("star_gain", 103, DESCRIPTION, True, ["RepositoryTrend"]),
    ("description", 103, EDIT, True, ["RepositoryTrend"]),
    ("reversal", 103, DESCRIPTION, True, ["RepositoryTrend"]),
    ("edit_again", 103, EDIT, True, ["RepositoryTrend"]),
    ("repeat", 103, EDIT, True, []),
]


class Catalog(BaseHTTPRequestHandler):
    def do_GET(self):
        index = self.server.scan
        _, stars, description, released, _ = SCANS[index]
        path = urlsplit(self.path).path
        if path == "/search/repositories":
            rows = [{"full_name": name, "html_url": f"https://github.com/{name}",
                     "stargazers_count": stars if name == REPOS[0] else 100,
                     "description": description if name == REPOS[0] else DESCRIPTION,
                     "topics": sorted(["catalog", "workflow"], reverse=bool(index % 2)),
                     "updated_at": f"2026-01-01T00:00:0{index}Z"} for name in REPOS]
            body = {"items": rows[::-1] if index % 2 else rows, "total_count": len(rows)}
        elif path == f"/repos/{REPOS[-1]}/events" and released:
            body = [{"id": "release-v1", "type": "ReleaseEvent", "created_at": self.server.published,
                     "payload": {"release": {"tag_name": "v1", "html_url": "https://example.org/releases/v1"}}}]
        else:
            body = []
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *_):
        pass


def poll(root, origin):
    with requests.Session() as session:
        session.trust_env = False
        run_intake_once(output_dir=root, repo_path=root, trend_config=GitHubTrendConfig(),
                        client=GitHubEventsClient(session=session, api_base_url=origin), proposal_mode="heuristic")


def observe(root):
    observed, prior_lessons, seen_items = {}, set(), set()
    previous_theme = {}
    passed = True
    with HTTPServer(("127.0.0.1", 0), Catalog) as peer:
        peer.published = datetime.now(timezone.utc).isoformat()
        thread = Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        try:
            for index, (label, stars, description, _, expected) in enumerate(SCANS):
                peer.scan = index
                subprocess.run([sys.executable, __file__, str(root), f"http://127.0.0.1:{peer.server_port}"],
                               check=True, capture_output=True, timeout=20)
                digest = json.loads((root / "latest.json").read_bytes())
                memory = json.loads((root / "memory.json").read_bytes())
                items = digest["items"]
                ids = {item["item_id"] for item in items}
                proposals = [item["proposal_id"] for item in digest["proposals"]]
                lessons = {lesson["lesson_id"] for lesson in memory["lessons"]}
                useful = sum(row["useful_signals"] for row in memory["repositories"].values())
                watched = {row["full_name"] for row in digest["source"]["repositories"]}
                observed[label] = {"items": len(items), "proposals": proposals, "new_lessons": len(lessons - prior_lessons),
                                   "useful_signals": useful, "watched": len(watched)}
                passed &= [item["event_kind"] for item in items] == expected and watched == set(REPOS)
                passed &= len(ids) == len(expected) and not ids.intersection(seen_items)
                passed &= len(proposals) == len(expected) and lessons - prior_lessons == set(proposals)
                if label == "release":
                    passed &= proposals == ["release-v1-1"] and any(
                        item["source_url"] == "https://example.org/releases/v1" for item in items)
                if expected == ["RepositoryTrend"]:
                    passed &= all(item["source_url"] == f"https://github.com/{REPOS[0]}" for item in items)
                    change = f"Stars changed to {stars}" if label == "star_gain" else f"Description changed to {description}"
                    fresh = [row["summary"] for row in memory["lessons"] if row["lesson_id"] not in prior_lessons]
                    passed &= len(fresh) == 1 and change in fresh[0]
                if not expected:
                    passed &= memory["theme_window"] == previous_theme
                previous_theme = memory["theme_window"]
                seen_items.update(ids)
                passed &= useful == len(seen_items) and lessons.issuperset(prior_lessons)
                prior_lessons = lessons
        finally:
            peer.shutdown()
            thread.join()
    return {"passed": passed, "observed": observed}


def test_restarted_trend_intake(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 3:
        poll(Path(sys.argv[1]), sys.argv[2])
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
