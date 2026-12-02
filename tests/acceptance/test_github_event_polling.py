"""Exercise feed checkpoints across process restarts and an interval poller's outages."""

import json
import subprocess
import sys
from contextlib import contextmanager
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
PREFIX_SCANS = [
    (0, "scheduled", [[("prefix", -5)], 504]),
    (90, "strict", [[("second", 80), ("prefix", -5)], 504]),
    (91, "scheduled", [[("second", 80), ("prefix", -5)], 504]),
    (120, "discovery", [[("second", 80)], 503]),
    (180, "discovery", [[("second", 80)], [("missed", -59), ("too-old", -61)]]),
    (181, "scheduled", [[("second", 80)], [("missed", -59), ("too-old", -61)]]),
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
            if rows == 429:
                self.send_response(429)
                deadline = START + timedelta(minutes=211, seconds=30)
                self.send_header("Retry-After", format_datetime(deadline, usegmt=True))
                self.end_headers()
                return
            if rows is None or isinstance(rows, int):
                self.send_error(rows or 503)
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


@contextmanager
def intake_session(root, port):
    with requests.Session() as session, patch.object(growth, "datetime", wraps=datetime) as clock:
        session.trust_env = False
        client = growth.GitHubEventsClient(session=session, api_base_url=f"http://127.0.0.1:{port}")
        yield clock, dict(output_dir=root, repo_path=root, client=client, lookback_hours=1, proposal_mode="heuristic")


def poll(root, port, minute, mode):
    with intake_session(root, port) as (clock, options):
        clock.now.return_value = START + timedelta(minutes=minute)
        options.update(repos=["fixture/quiet"])
        try:
            if mode == "strict":
                return delivery(next(growth._scheduled_intakes(0, **options)))
            options.update(trend_config=growth.GitHubTrendConfig() if mode == "discovery" else None)
            return delivery(growth.run_intake_once(allow_partial_feeds=mode == "scheduled", **options))
        except growth.GitHubUnavailable as error:
            return {"failure": str(error)}


def delivery(report):
    errors = (report.digest.get("source") or report.digest).get("event_fetch_errors", [])
    markdown = report.markdown_path.read_text(encoding="utf-8")
    return {
        "items": [row["item_id"] for row in report.digest["items"]],
        "warnings": {row["repo"]: row["error"] for row in errors if row["error"] in markdown},
    }


def scheduled(root, server):
    active, quiet = "fixture/active", "fixture/quiet"
    with intake_session(root, server.server_port) as (clock, options):
        options.update(repos=[quiet, active], max_events_per_repo=50)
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
        try:
            with patch.object(growth.time, "sleep", advance), patch.object(growth.console, "print"):
                reports = [delivery(report) for _, report in zip(range(4), growth._scheduled_intakes(60, **options))]
        except (RuntimeError, requests.RequestException) as error:
            return {"stopped": str(error)}
    delays, archives, snapshots = map(list, zip(*waits))
    checkpoints = [json.loads(snapshot[0])["last_poll_at_by_repo"] for snapshot in snapshots[:2]]
    return {"published": reports, "archives": archives, "delays": delays,
            "quiet_held": checkpoints[0][quiet] == checkpoints[1][quiet],
            "active_advanced": checkpoints[0][active] != checkpoints[1][active],
            "all_held": snapshots[1] == snapshots[2] == snapshots[3],
            "page_sizes": all(params == (["50"] if page == 1 else None) for _, page, params in server.pages),
            "quiet_second_pages": sum(path == f"/repos/{quiet}/events" and page == 2 for path, page, _ in server.pages)}


def observe(root, *, interval=False):
    root.mkdir(exist_ok=True)
    cursor = root / "state.json"
    if interval:
        cursor.write_text(json.dumps({
            "seen_event_ids": ["known"],
            "last_seen_at_by_repo": {"fixture/active": (START - timedelta(minutes=6)).isoformat()},
        }), encoding="utf-8")
    reports = []
    with HTTPServer(("127.0.0.1", 0), RepositoryFeed) as server:
        server.pages = []
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            if interval:
                return scheduled(root, server)
            for minute, mode, pages in PREFIX_SCANS:
                server.feeds = {"quiet": pages}
                command = [sys.executable, __file__, str(root), str(server.server_port), str(minute), mode]
                report = json.loads(subprocess.check_output(command, timeout=25))
                state = json.loads(cursor.read_bytes()) if cursor.exists() else {}
                reports.append({**report, "full_scan": state.get("last_poll_at_by_repo", {}).get("fixture/quiet"),
                                "archives": len(list(root.glob("github-growth-digest-*.json")))})
        finally:
            server.shutdown()
            worker.join()
    return reports


def expected_interval():
    items = [["newest", "tie", "cursor-tie", "legacy-late"], ["recent", "during-outage", "late"],
             ["boundary", "quiet-late"], []]
    warnings = {"fixture/quiet": "GitHub events request failed for fixture/quiet: HTTP 503"}
    return {"published": [dict(items=batch, warnings=warnings if index == 1 else {}) for index, batch in enumerate(items)],
            "archives": [1, 2, 2, 2, 3], "quiet_held": True, "active_advanced": True, "all_held": True,
            "delays": [60, 60, 60, 90, 60], "page_sizes": True, "quiet_second_pages": 4}


def test_scheduled_polls(tmp_path):
    assert observe(tmp_path, interval=True) == expected_interval()


def restarted_polls_passed(rows):
    warnings = [next(iter(row.get("warnings", {}).values()), "") for row in rows]
    return all((
        [row.get("items") for row in rows] == [["prefix"], None, ["second"], [], ["missed"], []],
        [row["archives"] for row in rows] == [1, 1, 2, 3, 4, 5],
        all("fixture/quiet" in warnings[index] and "HTTP 504" in warnings[index] for index in (0, 2)),
        "HTTP 504" in rows[1].get("failure", ""),
        "HTTP 503" in warnings[3] and not any(warnings[4:]),
        [row["full_scan"] for row in rows] == [None] * 4 + [
            (START + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z") for minute in (180, 181)
        ],
    ))


def test_restarted_polls(tmp_path):
    rows = observe(tmp_path)
    assert restarted_polls_passed(rows), rows


if __name__ == "__main__":
    if len(sys.argv) == 5:
        print(json.dumps(poll(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])))
    else:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            restarted = observe(root / "restart")
            interval = observe(root / "interval", interval=True)
        print(json.dumps({"passed": restarted_polls_passed(restarted) and interval == expected_interval(),
                          "observed": {"restarted": restarted, "interval": interval}}))
