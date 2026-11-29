"""Replay the harvested ChatGPT-account rejection and retry its model route."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from blackhole_agent.kernel_health import apply_health_reroute, load_kernel_health
from blackhole_agent.kernel_salvage import (
    classify_kernel_failure,
    classify_run_artifact,
    execute_kernel_turn_with_salvage,
    salvage_kernel_failure,
)
from blackhole_agent.unbound import KernelTurnResult

MODEL = "grok-4.6"
REFUSAL = f"The '{MODEL}' model is not supported when using Codex with a ChatGPT account."
WARNING = f"Unknown model {MODEL} is used. This will use fallback model metadata."
EVENT = json.dumps({"type": "turn.failed", "error": {"message": json.dumps({"error": {"message": REFUSAL}})}})
ARTIFACT = dict(returncode=1, stdout_tail=EVENT, stderr_tail=f"{WARNING}\n{REFUSAL}\n")


def observe(root):
    installed = {"codex", "grok"}
    error = "Codex CLI failed with exit code 1"
    failure = classify_run_artifact(ARTIFACT, error=error)
    salvage = salvage_kernel_failure(error=error, current_kernel="codex", artifact=ARTIFACT,
                                     installed_kernels=installed)
    warning = classify_kernel_failure(returncode=1, stderr_tail=WARNING, error=error)
    unrelated = classify_kernel_failure(returncode=1, stderr_tail="feature not supported on this host", error=error)
    quoted = classify_kernel_failure(returncode=0, stdout_tail=EVENT, stderr_tail=REFUSAL,
                                     last_message='{"status":"continue","summary":"quoted the rejection"}')
    state = SimpleNamespace(kernel="codex", session_id="", session_started=False, model=MODEL, repo_path=str(root))
    calls = []

    def runner(state, prompt, turn_dir, **kwargs):
        calls.append([state.kernel, state.model])
        if state.kernel == "codex":
            directory = turn_dir / "kernel"
            directory.mkdir()
            (directory / "latest-codex-run.json").write_text(json.dumps(ARTIFACT), encoding="utf-8")
            raise RuntimeError(error)
        return KernelTurnResult("grok", '{"status":"continue","summary":"peer served"}', "peer", ("grok",), "")

    _, decision, meta = execute_kernel_turn_with_salvage(
        state, "prompt", root / "turn", kernel_runner=runner, installed_kernels=installed, probe_peers=False,
    )
    reroute = apply_health_reroute("codex", load_kernel_health(root), installed, model=MODEL)
    observed = dict(
        refusal=[failure.class_id, failure.retryable], warning=[warning.class_id, warning.retryable],
        unrelated=unrelated.class_id, quoted=quoted.class_id, suggested=salvage.failover_kernel,
        next_step=salvage.decision["next_step"], status=decision.status,
        calls=calls, source=meta.get("source"), diagnosis=meta.get("class_id"), reroute=reroute,
    )
    return dict(passed=(
        observed["refusal"] == ["model_unavailable", False] and observed["warning"] == ["cli_error", True]
        and unrelated.class_id == "cli_error" and quoted.class_id != "model_unavailable"
        and salvage.failover_kernel == "grok" and salvage.decision["status"] == "continue"
        and "grok" in salvage.decision["next_step"]
        and calls == [["codex", MODEL], ["grok", None]] and (state.kernel, state.model) == ("grok", None)
        and (decision.status, meta.get("source"), meta.get("class_id")) == ("continue", "failover", "model_unavailable")
        and reroute == "grok"
    ), observed=observed)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
