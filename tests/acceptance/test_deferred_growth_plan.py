"""Recover work after its feed cursor and disposable checkout have moved on."""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent import github_growth as growth, kernel_health
from blackhole_agent.kernels import grok_cli


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "core.hooksPath=", "-c", "user.name=Test",
                                    "-c", "user.email=test@example.invalid", "-c", "commit.gpgSign=false", *args],
                                   cwd=repo).strip()


def wake(root, repo, phase, identifier=""):
    output = root / "reports"
    now = datetime(2026, 4, 1, 0 if phase in {"defer", "cooldown"} else 7, tzinfo=timezone.utc)
    args = ["--repo-path", str(repo), "--output-dir", str(output), "--kernel", "grok", "--model", "fixture",
            "--evolution-mode", "plan" if phase == "later" else "codex"]
    calls = []

    def feed(*args, **kwargs):
        calls.append("feed")
        if phase == "retry-wake":
            return []
        tag = "release-" + phase
        return [{"id": tag, "type": "ReleaseEvent", "created_at": datetime.now(timezone.utc).isoformat(),
                 "payload": {"release": {"tag_name": tag}}}]

    def transport(command, **kwargs):
        sandbox = command[command.index("--sandbox") + 1]
        calls.append(sandbox)
        if sandbox == "read-only":
            return subprocess.CompletedProcess(command, 1, "", "API error (status 402 Payment Required)")
        task = Path(command[command.index("--prompt-file") + 1]).read_bytes()
        Path(kwargs["cwd"], "delivered.txt").write_bytes(task)
        if phase == "interrupt":
            os._exit(43)  # Only the disposable CLI process takes this path.
        if phase == "winner":
            (root / "entered").touch()
            deadline = time.monotonic() + 30
            while not (root / "release").exists() and time.monotonic() < deadline:
                time.sleep(.02)
        return subprocess.CompletedProcess(command, 0, '{"text":"applied"}', "")

    if phase in {"defer", "later", "retry-wake"}:
        args += ["--repos", "demo/releases", "--proposal-mode", "hybrid" if phase == "defer" else "heuristic",
                 "--extra-instruction", "operator request " + phase]
    else:
        args += ["--resume-deferred-plan", identifier]
    if phase == "other-permissions":
        args += ["--sandbox", "read-only"]
    with (patch.object(kernel_health, "_utc_now", lambda moment=None: moment or now),
          patch.object(growth.GitHubEventsClient, "list_repository_events", side_effect=feed),
          patch.object(grok_cli.shutil, "which", return_value=None if phase == "no-binary" else "grok"),
          patch.object(grok_cli, "run_captured_process", side_effect=transport)):
        result = CliRunner().invoke(growth.app, args)
    match = re.search(r"--resume-deferred-plan ([0-9a-f]{64})", result.output)
    return {"exit": result.exit_code, "calls": calls, **({"id": match[1]} if match else {})}


def observe(root):
    reports, seed, other, peer = (root / name for name in ("reports", "seed", "other", "peer"))
    git(root, "init", "-qb", "main", str(seed))
    git(seed, "commit", "-qm", "seed", "--allow-empty")
    git(root, "clone", "-q", "--no-local", str(seed), str(other))
    git(root, "clone", "-q", "--no-local", str(seed), str(peer))
    plan_file = reports / "latest-self-evolution-plan.json"
    with TemporaryDirectory(dir=root) as original:
        git(root, "clone", "-q", "--no-local", str(seed), original)
        deferred = wake(root, Path(original), "defer")
        plan = json.loads(plan_file.read_bytes())
    later = wake(root, other, "later")
    newer = json.loads(plan_file.read_bytes())
    cursor = (reports / "state.json").read_bytes()
    identifier = deferred.get("id")
    facts = {"deferral": deferred["exit"], "first_calls": deferred["calls"], "original_retired": not Path(original).exists(),
             "new_plan": later["exit"] == 0 and newer["source_digest_id"] != plan["source_digest_id"]}
    if not identifier:
        facts["post_cooldown_wake"] = wake(root, seed, "retry-wake")
        delivery = seed / "delivered.txt"
        facts["exact_task"] = delivery.is_file() and delivery.read_text("utf-8") == plan["task"]
        return {"passed": False, "observed": facts}
    cooldown = wake(root, other, "cooldown", identifier)
    git(other, "commit", "-qm", "different base", "--allow-empty")
    wrong = wake(root, other, "wrong", identifier)
    with subprocess.Popen([sys.executable, __file__, str(root), str(seed), "winner", identifier],
                          stdout=subprocess.PIPE, text=True, encoding="utf-8") as worker:
        try:
            deadline = time.monotonic() + 30
            while not (root / "entered").exists() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            overlap = wake(root, peer, "overlap", identifier)
        finally:
            (root / "release").touch()
        winner = json.loads(worker.communicate(timeout=30)[0])
    repeat = wake(root, peer, "repeat", identifier)
    manifest = json.loads((reports / "latest-self-evolution-manifest.json").read_bytes())
    facts.update(cooldown=cooldown, wrong_base=wrong, overlapping=overlap, completed=winner, repeated=repeat,
                 exact_task=(seed / "delivered.txt").read_text("utf-8") == plan["task"],
                 right_branch=git(seed, "branch", "--show-current").decode() == plan["branch_name"],
                 wrong_untouched=git(other, "branch", "--format=%(refname:short)") == b"main",
                 rollback_points=[len(git(repo, "for-each-ref", "--format=%(refname)", "refs/blackhole-agent/rollback").splitlines())
                                  for repo in (seed, peer, other)],
                 original_evidence=manifest["source_digest_id"] == plan["source_digest_id"],
                 cursor_unchanged=(reports / "state.json").read_bytes() == cursor)
    expected = [(75, []), (1, []), (75, []), (0, ["workspace"]), (0, [])]
    outcomes = [(row["exit"], row["calls"]) for row in (cooldown, wrong, overlap, winner, repeat)]
    checks = ("original_retired", "new_plan", "exact_task", "right_branch", "wrong_untouched",
              "original_evidence", "cursor_unchanged")
    passed = (deferred["exit"] == 75 and deferred["calls"] == ["feed", "read-only"] and expected == outcomes
              and facts["rollback_points"] == [1, 0, 0] and all(facts[key] for key in checks))
    return {"passed": passed, "observed": facts}


def test_deferred_growth_plan(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result


def test_interrupted_dispatch_is_not_repeated(tmp_path):
    repo, peer = tmp_path / "seed", tmp_path / "peer"
    git(tmp_path, "init", "-qb", "main", str(repo))
    git(repo, "commit", "-qm", "seed", "--allow-empty")
    git(tmp_path, "clone", "-q", "--no-local", str(repo), str(peer))
    identifier = wake(tmp_path, repo, "defer")["id"]
    assert wake(tmp_path, repo, "other-permissions", identifier) == {"exit": 1, "calls": []}
    assert wake(tmp_path, repo, "no-binary", identifier) == {"exit": 1, "calls": []}
    assert git(repo, "branch", "--show-current") == b"main"
    proc = subprocess.run([sys.executable, __file__, str(tmp_path), str(repo), "interrupt", identifier], timeout=30)
    assert proc.returncode == 43 and (repo / "delivered.txt").is_file()
    assert wake(tmp_path, peer, "repeat", identifier) == {"exit": 1, "calls": []}
    assert git(peer, "branch", "--show-current") == b"main"


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(json.dumps(wake(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4])))
    else:
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}):
            try:
                print(json.dumps(observe(Path(directory))))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                print(json.dumps({"passed": False, "observed": {"error": str(error)}}))
