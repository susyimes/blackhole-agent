"""Measure releases delivered by restarted interval polls sharing a scarce request budget."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from blackhole_agent import github_growth as growth

START = datetime(2026, 6, 1, tzinfo=timezone.utc)
INITIAL = ["large", "alpha", "retired", "beta"]
REVISED = ["large", "beta", "new", "alpha"]
RELEASES = {
    "large": [[("large-1", -5)], [("large-2", -30), ("expired", -61)]],
    "alpha": [[("alpha-2", 175), ("alpha-1", -20)]],
    "beta": [[("beta-1", -15)]],
    "new": [[("new-1", 90), ("predates-subscription", 59)]],
}


class FeedPeer(BaseHTTPRequestHandler):
    def do_GET(self):
        peer = self.server
        url = urlsplit(self.path)
        if url.path == "/search/repositories":
            peer.reads.append("search")
            names = INITIAL if peer.minute < 120 else REVISED
            incomplete = peer.minute == 1
            if incomplete:
                names = ["large"]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"items": [{"full_name": "demo/" + repo} for repo in names],
                                         "incomplete_results": incomplete}).encode())
            return
        repo = url.path.split("/")[-2]
        page = int(parse_qs(url.query).get("page", ["1"])[0])
        status = 200 if peer.remaining else 403
        peer.reads.append(f"{repo}/{page}" if status == 200 else f"{repo}/{page} 403")
        peer.remaining = max(0, peer.remaining - 1)
        self.send_response(status)
        if status == 403 or peer.minute not in (0, 240):
            self.send_header("X-RateLimit-Remaining", str(peer.remaining))
            self.send_header("X-RateLimit-Reset", str(int((START + timedelta(minutes=peer.reset)).timestamp())))
        pages = RELEASES.get(repo, [[]])
        if status == 200 and page < len(pages):
            link = f"http://127.0.0.1:{peer.server_port}{url.path}?page={page + 1}"
            self.send_header("Link", f'<{link}>; rel="next"')
        self.end_headers()
        rows = [{"id": name, "type": "ReleaseEvent", "created_at": (START + timedelta(minutes=at)).isoformat(),
                 "payload": {"release": {"tag_name": name}}} for name, at in pages[page - 1] if at <= peer.minute]
        self.wfile.write(json.dumps(rows if status == 200 else {}).encode())

    def log_message(self, *_):
        pass


def poll(root, port, minute, mode):
    names = INITIAL if minute < 120 else REVISED
    now = START + timedelta(minutes=minute)

    class EndOfWake(Exception):
        pass

    with requests.Session() as session, patch.object(growth, "datetime", wraps=datetime) as clock:
        session.trust_env = False
        clock.now.return_value = now
        client = growth.GitHubEventsClient(session=session, api_base_url=f"http://127.0.0.1:{port}")
        reports = []
        with patch.object(growth, "time", wraps=growth.time) as timer:
            timer.sleep.side_effect = EndOfWake
            discovery = mode == "discovery"
            try:
                reports.extend(growth._scheduled_intakes(
                    0 if discovery else 60, repos=[] if discovery else ["demo/" + name for name in names],
                    trend_config=growth.GitHubTrendConfig() if discovery else None, output_dir=root, repo_path=root,
                    client=client, proposal_mode="heuristic", lookback_hours=1,
                ))
            except EndOfWake:
                pass
            delay = timer.sleep.call_args.args[0] if timer.sleep.called else None
    state_path = root / "state.json"
    state = json.loads(state_path.read_bytes()) if state_path.exists() else {}
    advanced = sorted(name.split("/")[1] for name, at in state.get("last_poll_at_by_repo", {}).items()
                      if datetime.fromisoformat(at.replace("Z", "+00:00")) == now)
    items = None
    if reports:
        items = sorted(row["item_id"] for row in reports[0].digest["items"] if row["event_kind"] == "ReleaseEvent")
    return {"items": items, "advanced": advanced, "delay": delay}


def observe(root, mode):
    # minute, available requests, wire reads, releases, completed feed checkpoints
    cases = [
        (0, 1, ["large/1", "large/2 403"], None, []),
        (1, 0, [], None, []),
        (120, 1, ["alpha/1"], ["alpha-1"], ["alpha"]),
        (240, 1, ["beta/1", "large/1 403"], ["beta-1"], ["beta"]),
        (360, 10, ["large/1", "large/2", "new/1", "alpha/1", "beta/1"],
         ["alpha-2", "large-1", "large-2", "new-1"], sorted(REVISED)),
        (361, 10, ["large/1", "large/2", "beta/1", "new/1", "alpha/1"], [], sorted(REVISED)),
    ]
    observed, passed, published = [], True, 0
    with HTTPServer(("127.0.0.1", 0), FeedPeer) as peer:
        Thread(target=peer.serve_forever, daemon=True).start()
        try:
            for minute, budget, reads, items, advanced in cases:
                peer.minute, peer.reset, peer.remaining, peer.reads = minute, (minute // 120 + 1) * 120, budget, []
                command = [sys.executable, __file__, str(root), str(peer.server_port), str(minute), mode]
                output = subprocess.check_output(command, text=True, timeout=20)
                result = json.loads(output.splitlines()[-1])
                archives = len(list(root.glob("github-growth-digest-*.json")))
                expected_delay = (peer.reset - minute) * 60 if budget <= 1 else 60
                if mode == "discovery":
                    reads, items, expected_delay = ["search", *reads], items or [], None
                published += items is not None
                observed.append({"minute": minute, "requests": peer.reads, "archives": archives, **result})
                passed &= result == {"items": items, "advanced": advanced, "delay": expected_delay} and archives == published
                passed &= sorted(peer.reads) == sorted(reads)
        finally:
            peer.shutdown()
    return {"passed": passed, "observed": observed}


def test_feed_quota_fairness(tmp_path):
    for mode in ("interval", "discovery"):
        result = observe(tmp_path / mode, mode)
        assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 5:
        print(json.dumps(poll(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])))
    else:
        with TemporaryDirectory() as tmp:
            results = {mode: observe(Path(tmp) / mode, mode) for mode in ("interval", "discovery")}
            print(json.dumps({"passed": all(row["passed"] for row in results.values()),
                              "observed": {mode: row["observed"] for mode, row in results.items()}}))
