"""Exercise feed checkpoints across process restarts and an interval poller's outages."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from blackhole_agent import github_growth as growth

START = datetime(2026, 1, 9, 12, tzinfo=timezone.utc)
# Each list is a page. None means the server failed on that page.
SCANS = [
    (0, {
        "active": [[("newest", -1), ("known", -6)], [("newest", -1), ("tie", -1), ("cursor-tie", -6), ("legacy-late", -20)]],
        "quiet": [[]],
    }),
    (180, {
        "active": [[("recent", 160), ("late", -35), ("expired", -61)]],
        "quiet": [[("during-outage", 30)], None],
    }),
    (240, {
        "active": [[("recent", 160), ("boundary", 120), ("expired-again", 119)]],
        "quiet": [[("during-outage", 30)], [("during-outage", 30), ("quiet-late", -59), ("too-old", -61)]],
    }),
]


class RepositoryFeed(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/search/repositories":
            self.send_response(200)
            payload = {"total_count": 0, "items": []}
        else:
            pages = self.server.feeds[url.path.split("/")[-2]]
            params = parse_qs(url.query)
            page = int(params.get("page", ["1"])[0])
            rows = pages[page - 1]
            self.server.pages.append((url.path, page, params.get("per_page")))
            if rows == "truncated":
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"[")
                return
            if rows is None:
                self.send_error(503)
                return
            if rows == 429:
                self.send_response(429)
                deadline = START + timedelta(minutes=211, seconds=30)
                self.send_header("Retry-After", format_datetime(deadline, usegmt=True))
                self.end_headers()
                return
            self.send_response(200)
            if page < len(pages):
                next_url = f"http://127.0.0.1:{self.server.server_port}{url.path}?page={page + 1}"
                self.send_header("Link", f'<{next_url}>; rel="next"')
            payload = [
                {"id": name, "type": "ReleaseEvent", "created_at": (START + timedelta(minutes=offset)).isoformat(),
                 "payload": {"action": "published", "release": {"tag_name": name}}}
                for name, offset in rows
            ]
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def log_message(self, *_):
        pass


def poll(root, port, minute):
    with requests.Session() as session, patch.object(growth, "datetime", wraps=datetime) as clock:
        session.trust_env = False
        clock.now.return_value = START + timedelta(minutes=minute)
        growth.run_intake_once(
            repos=["fixture/active", "fixture/quiet"], output_dir=root, repo_path=root,
            client=growth.GitHubEventsClient(session=session, api_base_url=f"http://127.0.0.1:{port}"),
            trend_config=growth.GitHubTrendConfig(), proposal_mode="heuristic", lookback_hours=1,
        )


def scheduled(root, server):
    active, quiet = "fixture/active", "fixture/quiet"
    options = dict(repos=[quiet, active], output_dir=root, repo_path=root, proposal_mode="heuristic",
                   lookback_hours=1, max_events_per_repo=50)
    with requests.Session() as session, patch.object(growth, "datetime", wraps=datetime) as clock:
        session.trust_env = False
        options["client"] = growth.GitHubEventsClient(session=session, api_base_url=f"http://127.0.0.1:{server.server_port}")
        scans = iter([*SCANS[:2], (200, {"active": ["truncated"], "quiet": [None]}),
                      (210, {"quiet": [[("during-outage", 30)], 429]}), *SCANS[2:], (241, SCANS[-1][1])])
        waits = []

        def advance(delay):
            snapshot = tuple((root / name).read_bytes() for name in ("state.json", "memory.json", "latest.json"))
            waits.append((delay, len(list(root.glob("github-growth-digest-*.json"))), snapshot))
            minute, server.feeds = next(scans)
            clock.now.return_value = START + timedelta(minutes=minute)

        minute, server.feeds = next(scans)
        clock.now.return_value = START + timedelta(minutes=minute)
        reports, warned = [], False
        with patch.object(growth.time, "sleep", advance):
            try:
                for _, report in zip(range(4), growth._scheduled_intakes(60, **options)):
                    warnings = report.digest.get("event_fetch_errors", [])
                    reports.append(([row["item_id"] for row in report.digest["items"]], [row["repo"] for row in warnings]))
                    if warnings:
                        detail = warnings[0]["error"]
                        warned = "HTTP 503" in detail and detail in report.markdown_path.read_text(encoding="utf-8")
            except (RuntimeError, requests.RequestException) as error:
                return {"stopped": str(error), "published": reports}
        server.feeds = {**server.feeds, "quiet": [None]}
        try:
            next(growth._scheduled_intakes(0, **options))
        except growth.GitHubUnavailable:
            strict = True
        else:
            strict = False
    delays, archives, snapshots = map(list, zip(*waits))
    checkpoints = [json.loads(snapshot[0])["last_poll_at_by_repo"] for snapshot in snapshots[:2]]
    return {"published": reports, "archives": archives, "strict": strict, "warned": warned, "delays": delays,
            "quiet_held": checkpoints[0][quiet] == checkpoints[1][quiet],
            "active_advanced": checkpoints[0][active] != checkpoints[1][active],
            "all_held": snapshots[1] == snapshots[2] == snapshots[3],
            "page_sizes": all(params == (["50"] if page == 1 else None) for _, page, params in server.pages),
            "quiet_second_pages": sum(path == f"/repos/{quiet}/events" and page == 2 for path, page, _ in server.pages)}


def observe(root, *, interval=False):
    root.mkdir(exist_ok=True)
    (root / "state.json").write_text(json.dumps({
        "seen_event_ids": ["known"],
        "last_seen_at_by_repo": {"fixture/active": (START - timedelta(minutes=6)).isoformat()},
    }), encoding="utf-8")
    releases, errors = [], []
    with HTTPServer(("127.0.0.1", 0), RepositoryFeed) as server:
        server.pages = []
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            if interval:
                return scheduled(root, server)
            for minute, feeds in [*SCANS, (241, SCANS[-1][1])]:
                server.feeds = feeds
                command = [sys.executable, __file__, str(root), str(server.server_port), str(minute)]
                subprocess.run(command, check=True, timeout=25)
                digest = json.loads((root / "latest.json").read_bytes())
                releases.append([row["item_id"] for row in digest["items"]])
                errors.append([row["repo"] for row in digest["source"]["event_fetch_errors"]])
        finally:
            server.shutdown()
            worker.join()
    return {"items": releases, "failed_feeds": errors}


EXPECTED = {
    "items": [["newest", "tie", "cursor-tie", "legacy-late"], ["recent", "late"],
              ["boundary", "during-outage", "quiet-late"], []],
    "failed_feeds": [[], ["fixture/quiet"], [], []],
}


def test_restarted_polls(tmp_path):
    assert observe(tmp_path) == EXPECTED


def expected_interval():
    return {"published": list(zip(EXPECTED["items"], EXPECTED["failed_feeds"])), "archives": [1, 2, 2, 2, 3],
            "strict": True, "warned": True, "quiet_held": True, "active_advanced": True, "all_held": True,
            "delays": [60, 60, 60, 90, 60], "page_sizes": True, "quiet_second_pages": 4}


def test_scheduled_polls(tmp_path):
    assert observe(tmp_path, interval=True) == expected_interval()


if __name__ == "__main__":
    if len(sys.argv) == 4:
        poll(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]))
    else:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            restarted = observe(root / "restart")
            interval = observe(root / "interval", interval=True)
        print(json.dumps({"passed": restarted == EXPECTED and interval == expected_interval(),
                          "observed": {"restarted": restarted, "interval": interval}}))
