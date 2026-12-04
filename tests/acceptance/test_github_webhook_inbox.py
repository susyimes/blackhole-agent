"""Deliver issue and PR changes over HTTP, restart the receiver and import its inbox offline."""

import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from blackhole_agent import github_growth as growth


REPO = "octo-labs/instrument"
SECRET = "local webhook integration fixture"


def observe(root):
    class LiveFeed:
        def list_repository_events(self, repo, *, per_page):
            return [{"id": "318501", "type": "WatchEvent", "created_at": datetime.now(timezone.utc).isoformat(),
                     "payload": {"action": "started"}}]

    output = root / "growth"
    growth.run_intake_once(output_dir=output, repo_path=root, repos=[REPO], client=LiveFeed(),
                           proposal_mode="heuristic")
    initial = json.loads((output / "state.json").read_bytes())
    command = [sys.executable, "-m", "blackhole_agent.github_growth", "--repos", REPO,
               "--output-dir", str(output), "--repo-path", str(root)]
    env = {**os.environ, "PYTHONPATH": str(Path(growth.__file__).resolve().parents[1]),
           "GITHUB_WEBHOOK_SECRET": SECRET, "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
           "NO_PROXY": "", "PYTHONUTF8": "1"}

    @contextmanager
    def receiver():
        log = root / "receiver.log"
        with log.open("w", encoding="utf-8") as stream:
            proc = subprocess.Popen([*command, "--webhook-port", "0"], cwd=root, env=env,
                                    stdout=stream, stderr=subprocess.STDOUT)
            try:
                until = time.monotonic() + 15
                while proc.poll() is None and time.monotonic() < until:
                    line = log.read_bytes().splitlines()
                    if line and line[0].endswith(b"}"):
                        ready = json.loads(line[0])
                        yield urlsplit(ready["url"]), ready["inbox"]
                        return
                    time.sleep(0.03)
                raise ValueError("Receiver did not accept connections: " + log.read_text(encoding="utf-8")[-350:])
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)

    def post(endpoint, ident, kind, document, secret=SECRET):
        body = json.dumps(document, ensure_ascii=False, indent=2).encode()
        headers = {"Content-Type": "application/json", "X-GitHub-Event": kind, "X-GitHub-Delivery": ident,
                   "X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}
        with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=8)) as http:
            http.request("POST", endpoint.path, body=body, headers=headers)
            with http.getresponse() as reply:
                reply.read()
                return reply.status

    def payload(key, number, route, title, action):
        url = f"https://github.com/{REPO}/{route}/{number}"
        return {"action": action, "repository": {"full_name": REPO, "private": False}, "sender": {"login": "octo"},
                key: {"number": number, "html_url": url, "title": title, "body": "Regression test",
                      "updated_at": f"2020-06-01T10:00:{number:02d}Z"}}

    def drain(inbox):
        subprocess.run([*command, "--event-archive", inbox], cwd=root, env=env, capture_output=True, check=True, timeout=30)

    issue = payload("issue", 7, "issues", "进度丢失", "opened")
    pr = payload("pull_request", 8, "pull", "Persist progress", "closed")
    issue_id, pr_id = str(uuid4()), str(uuid4())
    with receiver() as (endpoint, inbox):
        with closing(sqlite3.connect(inbox)) as storage:
            storage.execute("BEGIN IMMEDIATE")
            busy = post(endpoint, issue_id, "issues", issue)
            storage.rollback()
        issue_status = post(endpoint, issue_id, "issues", issue)
    with receiver() as (endpoint, inbox):
        redelivery = post(endpoint, issue_id, "issues", issue)
        conflict = post(endpoint, issue_id, "issues", {**issue, "action": "closed"})
        bad = post(endpoint, str(uuid4()), "issues", issue, secret="bad signature")
        outside = post(endpoint, str(uuid4()), "issues",
                       {**issue, "repository": {"full_name": "elsewhere/other", "private": False}})
        private = post(endpoint, str(uuid4()), "issues", {**issue, "repository": {"full_name": REPO, "private": True}})
        ping = post(endpoint, str(uuid4()), "ping", {"zen": "Keep it logically awesome.", "repository": issue["repository"]})
        with ThreadPoolExecutor(max_workers=2) as peers:
            pr_statuses = sorted(peers.map(lambda _: post(endpoint, pr_id, "pull_request", pr), range(2)))
        drain(inbox)

    digest = json.loads((output / "latest.json").read_bytes())
    items = sorted((i["event_kind"], i["summary"], i["source_url"]) for i in digest["items"])
    public_files = [*output.glob("github-growth-digest-*"), *(output / name for name in
                    ("state.json", "memory.json", "latest.json", "latest.md"))]
    before = {path: path.read_bytes() for path in public_files}
    drain(inbox)
    unchanged = (all(path.read_bytes() == contents for path, contents in before.items())
                 and set(output.glob("github-growth-digest-*")).issubset(before))
    state = json.loads((output / "state.json").read_bytes())
    learned = json.loads((output / "memory.json").read_bytes())["repositories"][REPO]["useful_signals"]
    cursor_ok = all(initial[key][REPO] == state[key][REPO] for key in ("last_poll_at_by_repo", "last_seen_at_by_repo"))
    statuses = {"storage_busy": busy, "issue": issue_status, "redelivery": redelivery, "conflict": conflict,
                "bad_signature": bad, "other_repo": outside, "private_repo": private, "ping": ping, "pr": pr_statuses}
    observed = {"http_statuses": statuses, "items": items, "learned_signals": learned,
                "repeat_import_unchanged": unchanged, "poll_cursor_preserved": cursor_ok}
    expected = [("IssuesEvent", f"{REPO}: opened issue: 进度丢失", issue["issue"]["html_url"]),
                ("PullRequestEvent", f"{REPO}: closed pull request: Persist progress", pr["pull_request"]["html_url"])]
    wanted = {"storage_busy": 503, "issue": 202, "redelivery": 200, "conflict": 409, "bad_signature": 403,
              "other_repo": 403, "private_repo": 403, "ping": 204, "pr": [200, 202]}
    return {"passed": statuses == wanted and items == expected
            and learned == 2 and unchanged and cursor_ok, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-github-webhooks-") as directory:
        try:
            verdict = observe(Path(directory))
        except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
            verdict = {"passed": False, "observed": {"receiver_or_import": str(error)}}
        print(json.dumps(verdict))
