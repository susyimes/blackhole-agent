import json
import subprocess
import sys
from pathlib import Path

import pytest

from blackhole_agent.kernels.codex_cli import CodexCliConfig, CodexCliKernel
from blackhole_agent.kernels.grok_cli import GrokCliConfig, GrokCliKernel
from blackhole_agent.kernels.kimi_cli import KimiCliConfig, KimiCliKernel
from blackhole_agent.kernels.run_receipt import reserve_run_paths


def test_orphaned_conflict_archive_reserves_its_original_run_name(tmp_path):
    first = tmp_path / "grok-run-20260714T173602Z.conflicts.pyz"
    first.write_bytes(b"retained archive")
    _, _, receipt = reserve_run_paths("grok", tmp_path, "20260714T173602Z")
    assert receipt.name == "grok-run-20260714T173602Z-001.json"
    assert first.read_bytes() == b"retained archive"


@pytest.mark.parametrize("provider,kernel,config,code,stderr,message", [
    ("codex", CodexCliKernel, CodexCliConfig(), 7, "boom", "partial failure details"),
    ("grok", GrokCliKernel, GrokCliConfig(model="fixture"), 7, "authentication failed", ""),
    ("grok", GrokCliKernel, GrokCliConfig(model="fixture"), 1, "status=402", "API error (status 402 Payment Required)"),
    ("kimi", KimiCliKernel, KimiCliConfig(model="fixture"), 7, "authentication failed", ""),
])
def test_failure_receipt(tmp_path, monkeypatch, provider, kernel, config, code, stderr, message):
    monkeypatch.setattr("shutil.which", lambda _: sys.executable)

    def process(command, **kwargs):
        stdout = ""
        if provider == "codex":
            Path(command[command.index("--output-last-message") + 1]).write_text(message, encoding="utf-8")
            stdout = "partial stdout"
        elif message:
            stdout = json.dumps({"type": "error", "message": message})
        return subprocess.CompletedProcess(command, code, stdout=stdout, stderr=stderr)

    with pytest.raises(RuntimeError, match=rf"{provider.title()} CLI failed with exit code {code}"):
        kernel(config, command_runner=process).run("Task", cwd=tmp_path, output_dir=tmp_path)
    receipt = json.loads((tmp_path / f"latest-{provider}-run.json").read_bytes())
    assert (receipt["returncode"], receipt["stderr_tail"], receipt["last_message"]) == (code, stderr, message)
    if provider == "kimi":
        assert receipt["session_id"] == ""
