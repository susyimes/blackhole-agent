"""The October 15 Cursor and September 4 Kimi refusals require model failover."""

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

MODEL = "grok-4.7-xhigh"
REFUSALS = {
    "cursor": f"Cannot use this model: {MODEL}. Available models: \n\nmissing terminal result",
    "kimi": 'error: failed to run prompt: Model "grok-4.6" is not configured in config.toml.',
}


def observe(root):
    installed = {"cursor", "grok"}
    classifications = {}
    for provider, stderr in REFUSALS.items():
        error = f"{provider.title()} CLI failed with exit code 1"
        receipt = dict(returncode=1, stderr_tail=stderr, decision_final=False)
        failure = classify_run_artifact(receipt, error=error)
        salvage = salvage_kernel_failure(error=error, current_kernel=provider, artifact=receipt,
                                         installed_kernels={provider, "grok"})
        classifications[provider] = [failure.class_id, failure.retryable, salvage.failover_kernel,
                                     salvage.decision["status"], salvage.decision["next_step"]]

    warning = classify_kernel_failure(returncode=1, stderr_tail="Unknown model grok-4.6 is used.")
    missing = classify_kernel_failure(returncode=1, stderr_tail="missing terminal result")
    timeout = classify_kernel_failure(timed_out=True, error="Timed out after 30 seconds.")
    spending = classify_kernel_failure(
        returncode=1, stderr_tail="status=403 Forbidden personal-team-blocked:spending-limit: You have run out of credits",
    )
    quoted = classify_kernel_failure(returncode=0, stderr_tail=REFUSALS["cursor"],
                                     last_message='{"status":"continue","summary":"quoted a model rejection"}')

    state = SimpleNamespace(kernel="cursor", session_id="", session_started=False, model=MODEL, repo_path=str(root))
    calls = []

    def runner(state, prompt, turn_dir, **kwargs):
        calls.append([state.kernel, state.model])
        if state.kernel == "cursor":
            directory = turn_dir / "kernel"
            directory.mkdir()
            receipt = dict(returncode=1, stderr_tail=REFUSALS["cursor"], decision_final=False)
            (directory / "latest-cursor-run.json").write_text(json.dumps(receipt), encoding="utf-8")
            raise RuntimeError("Cursor CLI failed (exit 1)")
        return KernelTurnResult("grok", '{"status":"continue","summary":"peer served"}', "peer", ("grok",), "")

    _, decision, meta = execute_kernel_turn_with_salvage(
        state, "prompt", root / "turn", kernel_runner=runner, installed_kernels=installed, probe_peers=False,
    )
    reroute = apply_health_reroute("cursor", load_kernel_health(root), installed, model=MODEL)
    controls = [warning.class_id, warning.retryable, missing.class_id, timeout.class_id, timeout.retryable,
                spending.class_id, quoted.class_id]
    return dict(passed=(
        all(row[:4] == ["model_unavailable", False, "grok", "continue"] and "grok" in row[4]
            for row in classifications.values())
        and controls[:6] == ["cli_error", True, "cli_error", "timeout", True, "quota_exhausted"]
        and quoted.class_id != "model_unavailable"
        and calls == [["cursor", MODEL], ["grok", None]] and (state.kernel, state.model) == ("grok", None)
        and (decision.status, meta.get("source"), meta.get("class_id")) == ("continue", "failover", "model_unavailable")
        and reroute == "grok"
    ), observed=dict(classifications=classifications, controls=controls, calls=calls, reroute=reroute,
                     status=decision.status, source=meta.get("source"), diagnosis=meta.get("class_id")))


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
