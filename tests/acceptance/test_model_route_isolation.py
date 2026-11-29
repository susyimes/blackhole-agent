"""Replay a provider model refusal across independently loaded missions."""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from blackhole_agent.kernel_salvage import execute_kernel_turn_with_salvage
from blackhole_agent.unbound import invoke_kernel_turn

REJECTED = "gpt-6.2-astra"
WORKING = "gpt-6.2-sol"
REFUSAL = f"The '{REJECTED}' model is not supported when using Codex with a ChatGPT account."
START = datetime(2026, 11, 19, 2, 28, tzinfo=timezone.utc)


def observe(root):
    observed = {}

    def turn(label, model, minute, *, reject=None, state=None):
        calls = []
        state = state or SimpleNamespace(
            kernel="codex", model=model, profile=None, return_kernel="", return_model=None,
            session_id="", session_started=False, workspace_path=str(root), repo_path=str(root), timeout_seconds=10,
        )

        def wire(argv, *, cwd, **kwargs):
            selected = argv[argv.index("--model") + 1] if "--model" in argv else None
            if "--output-last-message" not in argv:
                calls.append(["kimi", selected])
                stdout = "\n".join((
                    json.dumps(dict(role="assistant", content='{"status":"continue","summary":"Kimi served"}')),
                    json.dumps(dict(role="meta", type="session.resume_hint", session_id="fallback-session")),
                ))
                return subprocess.CompletedProcess(argv, 0, stdout, "")
            calls.append(["codex", selected])
            if reject:
                stdout = json.dumps(dict(type="turn.failed", error=dict(message=reject)))
                return subprocess.CompletedProcess(argv, 1, stdout, reject)
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                json.dumps(dict(status="continue", summary=f"Codex served {selected or 'default'}")), encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0, "", "")

        _, decision, meta = execute_kernel_turn_with_salvage(
            state, "Summarize this turn.", root / label, kernel_runner=invoke_kernel_turn,
            command_runner=wire, installed_kernels={"codex", "kimi"}, probe_peers=False,
            now=START + timedelta(minutes=minute),
        )
        observed[label] = dict(calls=calls, reply=decision.summary, diagnosis=meta.get("class_id"))
        return state

    retry = turn("initial_refusal", REJECTED, 0, reject=REFUSAL)
    turn("other_model", WORKING, 1)
    turn("same_model", REJECTED, 2, reject=REFUSAL)
    turn("default_before_refusal", None, 3)
    turn("default_refusal", None, 4, reject=REFUSAL)
    turn("default_cooldown", None, 5, reject=REFUSAL)
    turn("other_model_after_default", WORKING, 6)
    turn("selected_model_recovery", REJECTED, 61, state=retry)
    turn("default_during_recovery", None, 61, reject=REFUSAL)
    turn("account_refusal", WORKING, 62, reject="401 Unauthorized")
    turn("account_cooldown", REJECTED, 63)
    turn("default_after_its_cooldown", None, 65)

    kimi = ["kimi", None]
    requested = ["codex", REJECTED]
    other = ["codex", WORKING]
    default = ["codex", None]
    expected = {
        "initial_refusal": [requested, kimi], "other_model": [other], "same_model": [kimi],
        "default_before_refusal": [default], "default_refusal": [default, kimi], "default_cooldown": [kimi],
        "other_model_after_default": [other], "selected_model_recovery": [requested],
        "default_during_recovery": [kimi],
        "account_refusal": [other, kimi], "account_cooldown": [kimi], "default_after_its_cooldown": [kimi],
    }
    passed = (
        all(observed[label]["calls"] == calls for label, calls in expected.items())
        and observed["other_model"]["reply"] == f"Codex served {WORKING}"
        and observed["selected_model_recovery"]["reply"] == f"Codex served {REJECTED}"
        and observed["initial_refusal"]["diagnosis"] == observed["default_refusal"]["diagnosis"] == "model_unavailable"
        and observed["account_refusal"]["diagnosis"] == "auth_failed"
    )
    return dict(passed=passed, observed=observed)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
