"""Replay checkout extraction and portability against a real Git repository."""

import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
import tracemalloc
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import capability_portability as portability


def observe(base: Path) -> dict:
    repo = base / "repo"
    fixtures = {
        "src/package/__init__.py": b"NAME = 'checkout-fixture'\n",
        "tests/fixtures/static/\u2297.txt": b"unicode-sentinel\n",
        "capabilities/" + "/".join(["deepdir" * 5] * 6) + "/asset.js": b"deep-sentinel\n",
        "schemas/example.json": b"{}\n",
        "pyproject.toml": b"[project]\nname = 'checkout-fixture'\n",
    }
    caps = repo / "capabilities"
    release = caps / "release.txt"
    ledger = {"capabilities": {"domain.tool-routing": {"last_proof_exit_code": 0}}}
    for name, data in {**fixtures, "capabilities/ledger.json": json.dumps(ledger).encode(),
                       "capabilities/release.txt": b"original\n"}.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "core.longpaths=true", "-c", "user.name=Fixture",
             "-c", "user.email=fixture@example.test", "-c", "commit.gpgsign=false", *args],
            cwd=repo, stderr=subprocess.PIPE, timeout=30,
        ).decode().strip()

    block = b"a" * (1024 * 1024)
    digest = hashlib.sha256()
    with (caps / "data.bin").open("wb") as payload:
        for _ in range(32):
            payload.write(block)
            digest.update(block)
    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("commit", "-qm", "original release")
    first = git("rev-parse", "HEAD")
    release.write_bytes(b"replacement\n")
    git("commit", "-qam", "next release")
    second = git("rev-parse", "HEAD")
    git("update-ref", "HEAD", first)
    release.write_bytes(b"working-tree edit\n")

    seen = {}

    def watchdog(checkout):
        release_copy = checkout / "capabilities" / "release.txt"
        sha = hashlib.sha256()
        with (release_copy.parent / "data.bin").open("rb") as payload:
            for chunk in iter(lambda: payload.read(65536), b""):
                sha.update(chunk)
        seen[checkout.name] = {
            "release": release_copy.read_bytes().decode(), "payload_sha256": sha.hexdigest(),
            "fixture_mismatches": [name for name, data in fixtures.items() if (checkout / name).read_bytes() != data],
        }
        red = json.loads((release_copy.parent / "ledger.json").read_bytes())[
            "capabilities"]["domain.tool-routing"]["last_proof_exit_code"] != 0
        if checkout.name == "checkout-a":
            release_copy.write_bytes(b"private checkout edit\n")
            git("update-ref", "HEAD", second, first)
        return {"ok": not red, "exit_code": int(red), "healthy_count": int(not red), "goal_count": 1,
                "report_digest": sha.hexdigest(), "drifted_goals": ["routed-triage-record"] if red else []}

    grade = {"ok": True, "application_score": 1, "unsolvable_count": 0, "synthesis_score": 1,
             "report_digest": "fixture"}
    with (patch.object(portability, "REPO_ROOT", repo), patch.object(portability, "_watchdog_summary", watchdog),
          patch.object(portability, "_application_summary", return_value=grade),
          patch.object(portability, "_synthesis_summary", return_value=grade)):
        tracemalloc.start()
        try:
            result = portability.run_portability_plane()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    file_count = result["checkouts"]["pristine_a"]["archive"]["file_count"]
    observed = {"checkout_contents": seen, "expected_payload_sha256": digest.hexdigest(), "file_count": file_count,
                "peak_python_bytes": peak, "head_advanced": git("rev-parse", "HEAD") == second,
                "dirty_source_preserved": release.read_bytes() == b"working-tree edit\n",
                "portability_ok": result["ok"]}
    expected = {"release": "original\n", "payload_sha256": digest.hexdigest(), "fixture_mismatches": []}
    passed = (seen == dict.fromkeys(("checkout-a", "checkout-b", "checkout-c"), expected)
              and peak < 8 * 1024 * 1024 and observed["head_advanced"] and observed["dirty_source_preserved"]
              and file_count == len(fixtures) + 3 and result["ok"])
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    temp = tempfile.gettempdir()
    if os.name == "nt":
        temp = "\\\\?\\" + str(Path(temp).resolve())
    with tempfile.TemporaryDirectory(prefix="bh-portability-", dir=temp) as scratch:
        try:
            result = observe(Path(scratch))
        except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
            result = {"passed": False, "observed": {"error": str(error)}}
    print(json.dumps(result, sort_keys=True))
