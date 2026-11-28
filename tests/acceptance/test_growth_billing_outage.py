"""Replay the two Grok 402 responses from supervisor wake 20260714T173548Z."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def wake(root, index, hour, mode, proposals, proposal_model, model, reply):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(1_800_000_000 + hour * 3600, tz)

    with patch("datetime.datetime", Clock):
        from typer.testing import CliRunner
        from blackhole_agent import github_growth as growth
        from blackhole_agent.kernels import grok_cli

        repo = root / f"checkout-{index}"
        output = root / "growth"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
                        "-c", "commit.gpgSign=false", "commit", "-qm", "seed", "--allow-empty"], cwd=repo, check=True)
        calls = []
        tag = f"release-{index}"
        event = {"id": tag, "type": "ReleaseEvent", "created_at": Clock.now(timezone.utc).isoformat(),
                 "payload": {"release": {"tag_name": tag}}}

        def transport(command, **kwargs):
            sandbox = command[command.index("--sandbox") + 1]
            calls.append(sandbox)
            if reply in {"billing", "billing-json"}:
                message = "API error (status 402 Payment Required): Grok Build usage balance exhausted"
                error = json.dumps({"type": "error", "message": message})
                return subprocess.CompletedProcess(command, 1, error, message if reply == "billing" else "")
            if reply == "ordinary":
                return subprocess.CompletedProcess(command, 1, '{"text":"prior incident: status 402"}', "API error (status 500)")
            return subprocess.CompletedProcess(command, 0, '{"text":"provider available"}', "")

        args = ["--repos", "demo/releases", "--repo-path", str(repo), "--output-dir", str(output),
                "--kernel", "grok", "--model", model, "--proposal-model", proposal_model,
                "--proposal-mode", proposals, "--evolution-mode", mode]
        with (patch.object(growth.GitHubEventsClient, "list_repository_events", return_value=[event]),
              patch.object(grok_cli.shutil, "which", return_value="grok"),
              patch.object(grok_cli, "run_captured_process", side_effect=transport)):
            result = CliRunner().invoke(growth.app, args)
        def document(name):
            try:
                return json.loads((output / name).read_bytes())
            except (FileNotFoundError, ValueError):
                return {}

        digest, plan = document("latest.json"), document("latest-self-evolution-plan.json")
        refs = subprocess.check_output(["git", "for-each-ref", "--format=%(refname)"], cwd=repo, text=True).splitlines()
        return {"exit": result.exit_code, "calls": calls, "releases": [item["item_id"] for item in digest.get("items", [])],
                "fresh_plan": plan.get("source_digest_id") == digest.get("digest_id") and tag in plan.get("task", ""),
                "branch_created": any(ref.startswith("refs/heads/") and ref != "refs/heads/main" for ref in refs),
                "rollback": any(ref.startswith("refs/blackhole-agent/rollback/") for ref in refs),
                "deferred": "deferred" in result.output.lower()}


def observe(root):
    # Every wake starts in a fresh interpreter and checkout with the same durable output directory.
    cases = [
        (0, "codex", "hybrid", "A", "A", "billing", 75, ["read-only"], False),
        (1, "plan", "hybrid", "A", "A", "billing", 0, [], False),
        (2, "codex", "heuristic", "A", "A", "billing", 75, [], False),
        (3, "codex", "hybrid", "A", "B", "ok", 0, ["workspace"], True),
        (6, "codex", "hybrid", "A", "A", "ok", 0, ["read-only", "workspace"], True),
        (7, "codex", "heuristic", "A", "A", "billing-json", 1, ["workspace"], True),
        (8, "codex", "hybrid", "A", "A", "billing", 75, [], False),
        (9, "codex", "hybrid", "B", "B", "ordinary", 1, ["read-only", "workspace"], True),
        (10, "codex", "heuristic", "B", "B", "ok", 0, ["workspace"], True),
    ]
    observed = []
    passed = True
    for i, (hour, mode, proposals, reader, model, reply, code, calls, branch) in enumerate(cases):
        proc = subprocess.run([sys.executable, __file__, str(root), str(i), str(hour), mode, proposals, reader, model, reply],
                              capture_output=True, text=True, timeout=20, check=True)
        row = json.loads(proc.stdout)
        observed.append(row)
        passed &= (row["exit"], row["calls"], row["branch_created"]) == (code, calls, branch)
        passed &= row["rollback"] == branch and row["fresh_plan"] and row["releases"] == [f"release-{i}"]
        if code == 75:
            passed &= row["deferred"]
    return {"passed": passed, "observed": observed}


def test_wakes_during_billing_outage(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(json.dumps(wake(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), *sys.argv[4:])))
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
