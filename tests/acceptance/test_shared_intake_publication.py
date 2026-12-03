"""Import two release feeds through separate cursors and interrupt the first publisher."""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blackhole_agent import github_growth as growth


def worker(root, feed, hold):
    report = root / "reports"
    archive = root / f"{feed}.jsonl"
    repo = f"example/{feed}"
    event = {"repo": {"name": repo}, "id": feed, "type": "ReleaseEvent", "created_at": "2026-07-01T00:00:00Z",
             "payload": {"release": {"tag_name": feed}}}
    archive.write_text(json.dumps(event), encoding="utf-8")
    replace = os.replace

    def install(src, dest):
        replace(src, dest)
        if hold and Path(dest) == report / "latest.json":
            (root / "first-published").touch()
            sys.stdin.buffer.read(1)

    with patch("os.replace", install), patch.object(growth, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 7, 2, tzinfo=timezone.utc)
        (root / f"{feed}.started").touch()
        growth.app(["--repos", repo, "--event-archive", str(archive), "--repo-path", str(root),
                    "--output-dir", str(report), "--state", str(root / f"{feed}.cursor")], standalone_mode=False)


@contextmanager
def start(root, feed, *, hold=False):
    root.mkdir(exist_ok=True)
    env = {**os.environ, "PYTHONPATH": str(Path(growth.__file__).resolve().parents[1])}
    with subprocess.Popen([sys.executable, __file__, str(root), feed, *(["hold"] if hold else [])],
                          env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()


def wait_for(path, process):
    deadline = time.monotonic() + 10
    while not path.exists():
        if process.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError(f"Writer did not reach {path.name}")
        time.sleep(.01)


def outputs(root):
    reports = root / "reports"
    paths = [*reports.glob("github-growth-digest-*"), *reports.glob("latest.*"), reports / "memory.json",
             *root.glob("*.cursor")]
    return {path.name: path.read_bytes() for path in paths if path.is_file() and not path.name.endswith(".guard")}


def overlap(root, *, interrupt):
    with start(root, "alpha", hold=True) as first:
        wait_for(root / "first-published", first)
        with start(root, "beta") as second:
            wait_for(root / "beta.started", second)
            if interrupt:
                first.kill()
            else:
                first.stdin.write(b"1")
                first.stdin.flush()
            code = first.wait(15)
            if (not interrupt and code != 0) or second.wait(15) != 0:
                raise RuntimeError("Overlapping import failed")
    return outputs(root)


def observe(root):
    control, shared = root / "serial", root / "overlap"
    for feed in ("alpha", "beta"):
        with start(control, feed) as writer:
            if writer.wait(15):
                raise RuntimeError("Serial reference import failed")
    expected = outputs(control)
    concurrent = overlap(root / "both-finish", interrupt=False) == expected
    committed = overlap(shared, interrupt=True)
    archives = [json.loads(data) for name, data in sorted(committed.items())
                if name.startswith("github-growth-digest-") and name.endswith(".json")]
    feeds = [[row["item_id"] for row in digest["items"]] for digest in archives]
    cursors = {name: json.loads(data)["seen_event_ids"] for name, data in committed.items() if name.endswith(".cursor")}
    linked = len(archives) == 2 and archives[1]["memory_parent_digest_id"] == archives[0]["digest_id"]
    retry_codes = []
    for feed in ("alpha", "beta"):
        with start(shared, feed) as retry:
            retry_codes.append(retry.wait(15))
    unchanged = outputs(shared) == committed
    recovered = shared / "rebuilt.json"
    growth.rebuild_growth_memory(shared / "reports", shared / "beta.cursor", recovered)
    rebuilt = recovered.read_bytes() == expected["memory.json"]
    observed = {"releases": feeds, "cursors": cursors, "linked": linked, "retry_codes": retry_codes,
                "retries_unchanged": unchanged, "both_writers_match_serial": concurrent,
                "recovered_outputs_match_serial": committed == expected, "byte_exact_rebuild": rebuilt}
    passed = (feeds == [["alpha"], ["beta"]] and cursors == {"alpha.cursor": ["alpha"], "beta.cursor": ["beta"]}
              and linked and retry_codes == [0, 0] and unchanged and concurrent and committed == expected and rebuilt)
    return {"passed": passed, "observed": observed}


def test_shared_intake_publication(tmp_path):
    verdict = observe(tmp_path)
    assert verdict["passed"], verdict["observed"]


if __name__ == "__main__":
    if len(sys.argv) > 1:
        worker(Path(sys.argv[1]), sys.argv[2], len(sys.argv) > 3)
    else:
        with TemporaryDirectory() as temporary:
            try:
                result = observe(Path(temporary))
            except Exception as exc:
                result = {"passed": False, "observed": {"error": str(exc)}}
            print(json.dumps(result))
