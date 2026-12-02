"""Backfill a gap from overlapping GH Archive files, then resume the live feed."""

import gzip
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent import github_growth as growth


REPO = "vpg/titon.cache"


def release(event_id, when, tag, name=""):
    return {"id": event_id, "type": "ReleaseEvent", "created_at": when, "public": True, "repo": {"name": REPO},
            "payload": {"action": "published", "release": {
                "tag_name": tag, "name": name, "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
            }}}


# Release fields from https://data.gharchive.org/2015-01-01-15.json.gz
FIRST = release("2489652102", "2015-01-01T15:02:17Z", "v1.0")
MIDDLE = release("2489656800", "2015-01-01T15:12:29Z", "v1.1")
LAST = release("2489661702", "2015-01-01T15:23:24Z", "v1.2", "Use packagist")


def live_poll(root, when, rows):
    class Feed:
        def list_repository_events(self, repo, *, per_page):
            return rows

    with patch.object(growth, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromisoformat(when)
        return growth.run_intake_once(repos=[REPO], client=Feed(), repo_path=root, output_dir=root / "reports",
                                      lookback_hours=1, proposal_mode="heuristic").digest


def observe(root):
    reports = root / "reports"

    def snapshot():
        return {path.name: path.read_bytes() for path in reports.iterdir() if not path.name.endswith(".guard")}

    def backfill(*paths):
        args = ["--repos", REPO, "--repo-path", str(root), "--output-dir", str(reports)]
        for path in paths:
            args.extend(["--event-archive", str(path)])
        return CliRunner().invoke(growth.app, args)

    live_poll(root, "2015-01-01T15:03:00+00:00", [FIRST])
    # A later successful but empty poll puts both missing releases outside the live lookback.
    live_poll(root, "2015-01-02T15:00:00+00:00", [])
    checkpoints = json.loads((reports / "state.json").read_bytes())
    plain, zipped, broken = (root / name for name in ("a.jsonl", "b.json.gz", "truncated.json.gz"))
    unrelated = {**LAST, "id": "other", "repo": {"name": "other/repo"}}
    private = {**LAST, "id": "private", "public": False}
    plain.write_text("\n".join(map(json.dumps, [FIRST, MIDDLE, unrelated, private])) + "\n", encoding="utf-8")
    zipped.write_bytes(gzip.compress(("\n".join(map(json.dumps, [MIDDLE, LAST])) + "\n").encode()))
    broken.write_bytes(zipped.read_bytes()[:-4])
    before = snapshot()
    with (patch("requests.Session.send", side_effect=AssertionError("unexpected HTTP call")) as http,
          patch.object(growth, "run_proposal_interpretation_kernel", side_effect=AssertionError("unexpected model")) as model):
        rejected = backfill(plain, broken)
        atomic = rejected.exit_code != 0 and snapshot() == before
        result = backfill(plain, zipped)
        if result.exit_code:
            known = json.loads(before["memory.json"])["repositories"][REPO]["useful_signals"]
            return {"passed": False, "observed": {"import_exit": result.exit_code, "releases_before_backfill": known,
                                                   "diagnostic": result.output.strip()[-300:] or str(result.exception)}}
        committed = snapshot()
        state = json.loads(committed["state.json"])
        digest = json.loads(committed["latest.json"])
        retry = backfill(zipped, plain)
        replay_noop = retry.exit_code == 0 and snapshot() == committed
    checkpoint_intact = all(state[k] == checkpoints[k] for k in checkpoints if k != "seen_event_ids")
    # This live event arrived after the last real scan but well before the next poll's lookback.
    late = release("late", "2015-01-02T16:00:00Z", "next")
    resumed = live_poll(root, "2015-01-03T15:00:00+00:00", [FIRST, MIDDLE, LAST, late])
    memory = json.loads((reports / "memory.json").read_bytes())
    urls = [item["source_url"] for item in digest["items"]]
    expected = [row["payload"]["release"]["html_url"] for row in (LAST, MIDDLE)]
    expected_lessons = [[row["payload"]["release"]["html_url"]] for row in (FIRST, MIDDLE, LAST, late)]
    source = {"kind": "github_event_archive", "files": [plain.name, zipped.name]}
    observed = {"backfilled_urls": urls, "live_after": [item["item_id"] for item in resumed["items"]],
                "useful_signals": memory["repositories"][REPO]["useful_signals"],
                "damaged_batch_atomic": atomic, "repeat_noop": replay_noop, "checkpoint_intact": checkpoint_intact,
                "archive_http_calls": http.call_count, "archive_model_calls": model.call_count}
    passed = (atomic and replay_noop and checkpoint_intact and not http.called and not model.called and urls == expected
              and digest.get("source") == source and state["seen_event_ids"] == sorted(row["id"] for row in (FIRST, MIDDLE, LAST))
              and observed["live_after"] == ["late"] and observed["useful_signals"] == 4
              and sorted(lesson["evidence_urls"] for lesson in memory["lessons"]) == sorted(expected_lessons))
    return {"passed": passed, "observed": observed}


def test_archive_backfill(tmp_path):
    verdict = observe(tmp_path)
    assert verdict["passed"], verdict["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        try:
            result = observe(Path(directory))
        except Exception as error:
            result = {"passed": False, "observed": {"error": f"{type(error).__name__}: {error}"}}
        print(json.dumps(result))
