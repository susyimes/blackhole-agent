"""Replay the July 31 Kimi launch failure and the guards for legacy Windows launchers."""

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.kernel_salvage import classify_kernel_failure, salvage_kernel_failure
from blackhole_agent.kernels.kimi_cli import KimiCliConfig, KimiCliKernel

# GBK stderr in mission 20260731T101902Z-e1bfdef8, turn two, decoded by that controller as UTF-8.
HARVESTED_STDERR = "\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\u032b\ufffd\ufffd\ufffd\ufffd\n"
KIMI_ERROR = "Kimi CLI failed with exit code 1"
ENGLISH = "The command line is too long.\n"
LONG_PROMPT = "x" * 12000


def launch(root, shim, prompt):
    calls = []

    def record(command, **kwargs):
        calls.append(command[-1])
        stdout = '{"role":"assistant","content":"ok"}\n{"role":"meta","type":"session.resume_hint","session_id":"short"}'
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    try:
        KimiCliKernel(KimiCliConfig(kimi_bin=str(shim)), command_runner=record).run(
            prompt, cwd=root, output_dir=root / "out", timeout_seconds=5,
        )
    except RuntimeError as error:
        return calls, str(error)
    return calls, ""


def observe(root):
    def classify(stderr, code=1):
        return classify_kernel_failure(returncode=code, stderr_tail=stderr, error=KIMI_ERROR if code else "",
                                       last_message="" if code else "finished")

    death = classify(HARVESTED_STDERR)
    english = classify(ENGLISH)
    win206 = classify("The filename or extension is too long.\n")
    bare = classify("warning: the path is too long\n")
    zero = classify(ENGLISH, 0)
    artifact = dict(returncode=1, timed_out=False, stderr_tail=HARVESTED_STDERR, stdout_tail="", last_message="")
    salvage = salvage_kernel_failure(error=KIMI_ERROR, current_kernel="kimi", artifact=artifact,
                                     installed_kernels=set(), allow_failover=True)

    shim = root / "kimi.CMD"
    shim.write_text("@echo off\n", encoding="ascii")
    shim.chmod(0o755)
    overflow, overflow_error = launch(root, shim, LONG_PROMPT)
    short, short_error = launch(root, shim, "ping")
    entry = root / "node_modules/@moonshot-ai/kimi-code/dist/main.mjs"
    entry.parent.mkdir(parents=True)
    entry.touch()
    (root / "node.exe").touch()
    node, node_error = launch(root, shim, LONG_PROMPT)
    observed = dict(death_class=death.class_id, death_retryable=death.retryable, english_class=english.class_id,
                    win206_class=win206.class_id, bare_class=bare.class_id, bare_retryable=bare.retryable,
                    zero_class=zero.class_id, salvage_class=salvage.class_id, salvage_status=salvage.decision.get("status"),
                    overflow_spawned=bool(overflow), overflow_error=overflow_error, short_ok=short == ["ping"],
                    short_error=short_error, node_ok=node == [LONG_PROMPT], node_error=node_error)
    refused = "command_line_too_long"
    passed = (all(item.class_id == refused and not item.retryable for item in (death, english, win206))
              and bare.class_id == "cli_error" and bare.retryable and zero.class_id != refused
              and salvage.class_id == refused and salvage.decision.get("status") == "blocked"
              and not overflow and "命令行太长" in overflow_error
              and observed["short_ok"] and observed["node_ok"] and not short_error and not node_error)
    return passed, observed


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="kimi-cmd-limit-") as tmp:
            passed, observed = observe(Path(tmp))
    except Exception as error:
        passed, observed = False, {"error": str(error)}
    print(json.dumps({"passed": passed, "observed": observed}))
