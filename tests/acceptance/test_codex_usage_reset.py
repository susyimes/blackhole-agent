"""Replay the 5:12 AM refusal from supervisor pass 20260618T205206Z."""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def wake(root, local_time, refused):
    instant = datetime.fromisoformat(local_time).timestamp()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(instant, tz)

    with patch("datetime.datetime", Clock):
        from typer.testing import CliRunner
        from blackhole_agent import github_growth as growth, unbound
        from blackhole_agent.kernels import codex_cli

        release = f"release-{int(instant)}"
        message = ("You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage "
                   "to purchase more credits or try again at 5:12 AM.")
        calls = []

        def transport(argv, **kwargs):
            if "--output-last-message" in argv:
                stage = argv[argv.index("--sandbox") + 1] if "--sandbox" in argv else "unbound"
                calls.append(stage)
                if refused:
                    if "--json" in argv:
                        event = json.dumps({"type": "turn.failed", "error": {"message": message}})
                        return subprocess.CompletedProcess(argv, 1, event, "")
                    return subprocess.CompletedProcess(argv, 1, "", "ERROR: " + message)
                answer = json.dumps({"status": "continue", "summary": "Codex served " + release})
                Path(argv[argv.index("--output-last-message") + 1]).write_text(answer, encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, '{"type":"thread.started","thread_id":"serving"}', "")
            calls.append("peer")
            answer = json.dumps({"status": "continue", "summary": "Peer served " + release})
            return subprocess.CompletedProcess(argv, 0, json.dumps({"role": "assistant", "content": answer}), "")

        checkout = root / release
        subprocess.run(["git", "init", "-qb", "main", str(checkout)], check=True)
        subprocess.run(["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
                        "-c", "commit.gpgSign=false", "commit", "-q", "--allow-empty", "-m", "seed"],
                       cwd=checkout, check=True)
        output = root / "growth"
        event = {"id": release, "type": "ReleaseEvent", "created_at": Clock.now(timezone.utc).isoformat(),
                 "payload": {"release": {"tag_name": release}}}
        with (patch.object(growth.GitHubEventsClient, "list_repository_events", return_value=[event]),
              patch.object(codex_cli, "run_captured_process", side_effect=transport)):
            result = CliRunner().invoke(growth.app, [
                "--repos", "fixture/releases", "--repo-path", str(checkout), "--output-dir", str(output),
                "--kernel", "codex", "--model", "fixture", "--proposal-mode", "hybrid", "--evolution-mode", "codex",
            ])
        digest = json.loads((output / "latest.json").read_bytes())
        plan = json.loads((output / "latest-self-evolution-plan.json").read_bytes())
        fresh = plan["source_digest_id"] == digest["digest_id"] and release in plan["task"]
        served = False
        if result.exit_code == 0:
            receipt = json.loads((output / "latest-self-evolution-run.json").read_bytes())
            served = json.loads(receipt["last_message"])["summary"] == "Codex served " + release
        growth_result = {"exit": result.exit_code, "calls": calls.copy(), "fresh_plan": fresh, "served": served}
        calls.clear()

        mission = root / "mission"
        mission.mkdir(exist_ok=True)
        path = mission / "state.json"
        state = unbound.load_mission(path) if path.exists() else unbound.UnboundMission(
            1, "usage-reset", "", "", str(mission), str(mission), "main", "main", kernel="codex", model="fixture",
        )
        with patch("shutil.which", return_value=sys.executable):
            _, decision, _ = unbound.execute_kernel_turn_with_salvage(
                state, release, mission / release, kernel_runner=unbound.invoke_kernel_turn,
                command_runner=transport, installed_kernels={"codex", "kimi"},
            )
        unbound.save_mission(path, state)
        return {"growth": growth_result, "unbound_calls": calls, "unbound_reply": decision.summary}


def observe(root):
    refused = (75, ["read-only"], ["unbound", "peer"], "Peer")
    waiting = (75, [], ["peer"], "Peer")
    ready = (0, ["read-only", "workspace-write"], ["unbound"], "Codex")
    cases = {
        "2026-06-19T04:52:00": refused, "2026-06-19T05:11:59": waiting, "2026-06-19T05:12:00": ready,
        "2026-06-19T16:00:00": refused, "2026-06-20T04:15:00": waiting,
        "2026-06-20T05:11:59": waiting, "2026-06-20T05:12:00": ready,
    }
    observed, expected = {}, {}
    provider_env = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                    "GOOGLE_APPLICATION_CREDENTIALS")
    env = {key: value for key, value in os.environ.items() if key not in provider_env}
    for moment, case in cases.items():
        code, growth_calls, mission_calls, provider = case
        child = subprocess.run([sys.executable, __file__, str(root), moment, str(int(case == refused))],
                               capture_output=True, text=True, env=env, check=True, timeout=30)
        observed[moment] = json.loads(child.stdout)
        expected[moment] = {
            "growth": {"exit": code, "calls": growth_calls, "fresh_plan": True, "served": code == 0},
            "unbound_calls": mission_calls,
            "unbound_reply": f"{provider} served release-{int(datetime.fromisoformat(moment).timestamp())}",
        }
    return {"passed": observed == expected, "observed": observed}


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(json.dumps(wake(Path(sys.argv[1]), sys.argv[2], bool(int(sys.argv[3])))))
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
