"""Lose the learned memory, restore it offline, and compare the next ranked proposals."""

import json
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent import github_growth as growth


COLD, HOT = "example/cold", "example/hot"


def poll(root, hour, *events):
    stamp = f"2026-06-15T{hour}:00:00+00:00"

    class Feed:
        def list_repository_events(self, repo, *, per_page):
            return [{"id": event_id, "type": "IssuesEvent", "created_at": stamp,
                     "payload": {"issue": {"title": "Improve workflow tests"}}}
                    for source, event_id in events if source == repo]

    with patch.object(growth, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromisoformat(stamp)
        result = growth.run_intake_once(repos=[COLD, HOT], output_dir=root, repo_path=root,
                                        proposal_mode="heuristic", client=Feed())
    return [p["proposal_id"] for p in result.digest["proposals"]]


def rebuild(root):
    return CliRunner().invoke(growth.app, ["--rebuild-memory", "--output-dir", str(root)])


def observe(root):
    source, restored = root / "control", root / "recovered"
    for hour, event_id in [("12", "first"), ("11", "second"), ("11", "third")]:
        poll(source, hour, (HOT, event_id))
    shutil.copytree(source, restored)
    memory = restored / "memory.json"
    expected = memory.read_bytes()
    memory.unlink()
    originals = {p: p.read_bytes() for p in restored.iterdir() if not p.name.endswith(".guard")}
    history = sorted(restored.glob("github-growth-digest-*.json"))
    probe_events = [(COLD, "cold-next"), (HOT, "hot-next")]
    control = poll(source, "13", *probe_events)
    with patch("requests.Session.send", side_effect=AssertionError("unexpected HTTP")) as http:
        first = rebuild(restored)
        exact = memory.exists() and memory.read_bytes() == expected
        repeat = rebuild(restored)
    unchanged = all(p.read_bytes() == data for p, data in originals.items())
    repeated = repeat.exit_code == 0 and memory.exists() and memory.read_bytes() == expected
    if exact:
        # The clock moved backwards, so the chronologically latest file is the oldest publication.
        saved = history[-1].read_bytes()
        history[-1].unlink()
        rejected = rebuild(restored)
        gap_preserved = rejected.exit_code != 0 and memory.read_bytes() == expected
        history[-1].write_bytes(saved)
    else:
        gap_preserved = False
    rank = poll(restored, "13", *probe_events)
    learned = json.loads(memory.read_bytes())
    observations = {
        "rebuild_exit": first.exit_code, "exact_memory": exact, "repeat_identical": repeated,
        "history_and_cursor_intact": unchanged, "missing_parent_refused": gap_preserved, "network_calls": http.call_count,
        "control_rank": control, "restored_rank": rank, "hot_signals": learned["repositories"][HOT]["useful_signals"],
        "lessons": [lesson["proposal_id"] for lesson in learned["lessons"]],
    }
    passed = (first.exit_code == 0 and exact and repeated and unchanged and gap_preserved and not http.called
              and control == rank == ["hot-next-1", "cold-next-2"]
              and memory.read_bytes() == (source / "memory.json").read_bytes())
    return {"passed": passed, "observed": observations}


def test_rebuild_growth_memory(tmp_path):
    verdict = observe(tmp_path)
    assert verdict["passed"], verdict["observed"]


def test_legacy_upgrade_and_deliberate_reset(tmp_path):
    poll(tmp_path, "12", (HOT, "legacy"))
    archive = next(tmp_path.glob("github-growth-digest-*.json"))
    latest, memory = tmp_path / "latest.json", tmp_path / "memory.json"
    for path, key in ((archive, "memory_parent_digest_id"), (latest, "memory_parent_digest_id"),
                      (memory, "last_digest_id")):
        record = json.loads(path.read_bytes())
        del record[key]
        path.write_text(json.dumps(record), encoding="utf-8")
    duplicate = archive.with_stem(archive.stem + "-copy")
    duplicate.write_bytes(archive.read_bytes())
    poll(tmp_path, "11", (HOT, "after-upgrade"))
    expected = memory.read_bytes()
    memory.unlink()
    latest.unlink()
    assert rebuild(tmp_path).exit_code == 0 and memory.read_bytes() == expected
    duplicate.write_text(json.dumps({**json.loads(duplicate.read_bytes()), "items": []}), encoding="utf-8")
    assert rebuild(tmp_path).exit_code != 0 and memory.read_bytes() == expected
    duplicate.unlink()
    memory.unlink()
    poll(tmp_path, "10", (COLD, "fresh"))
    fresh = memory.read_bytes()
    assert [row["proposal_id"] for row in json.loads(fresh)["lessons"]] == ["fresh-1"]
    assert rebuild(tmp_path).exit_code == 0 and memory.read_bytes() == fresh


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
