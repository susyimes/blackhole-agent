"""Capture the process outcome and persist it before raising a CLI failure."""

import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from blackhole_agent.file_guard import atomic_write_text, json_text

FailureRecovery = Callable[[Path], dict[str, str]]
BeforeLaunch = Callable[[Path], None]
# An injected runner may replace subprocess.run after the kernel was constructed.
_DEFAULT_RUNNER = subprocess.run


def capture_cli_exit(
    command: list[str], runner: Callable, capture: Callable, *, cwd: Path, timeout: int,
    utf8_runner: bool = False, **options: Any,
) -> tuple[int, bool, str, str]:
    """Keep timeout output and the original exit code across all growth kernels."""
    try:
        if runner is _DEFAULT_RUNNER:
            completed = capture(command, cwd=cwd, timeout=timeout, **options)
        else:
            if utf8_runner:
                options.update(encoding="utf-8", errors="replace")
            completed = runner(command, cwd=cwd, timeout=timeout, capture_output=True, text=True, **options)
    except subprocess.TimeoutExpired as exc:
        return 124, True, timeout_text(exc.stdout), timeout_text(exc.stderr) or f"Timed out after {timeout} seconds."
    return int(completed.returncode), False, completed.stdout or "", completed.stderr or ""


@dataclass(frozen=True)
class CliRunResult:
    command: list[str]
    provider_preflight: dict[str, Any]
    returncode: int
    timed_out: bool
    task_path: Path
    last_message_path: Path
    result_path: Path
    stdout_tail: str
    stderr_tail: str
    last_message: str

    def receipt(self, cwd: Path, *, provider: str = "") -> dict[str, Any]:
        data = asdict(self)
        data.update(cwd=str(cwd), task_path=str(self.task_path), last_message_path=str(self.last_message_path))
        if provider:
            del data["result_path"]
            data.update(schema_version=1, provider=provider)
        else:
            data["result_path"] = str(self.result_path)
        return data

    def save(self, provider: str, receipt: dict[str, Any], on_failure: FailureRecovery | None = None) -> None:
        if on_failure is not None and (self.returncode or self.timed_out):
            # Keep the process outcome even if the controller stops during the Git export.
            pending = {**receipt, "edit_recovery": {"status": "pending"}}
            atomic_write_text(self.result_path, json_text(pending, ensure_ascii=True))
            receipt["edit_recovery"] = on_failure(self.result_path)
        text = json_text(receipt, ensure_ascii=True)
        atomic_write_text(self.result_path, text)
        atomic_write_text(self.result_path.with_name(f"latest-{provider}-run.json"), text)

    def check_exit(self, provider: str, timeout_seconds: int) -> None:
        if self.timed_out:
            raise TimeoutError(
                f"{provider} CLI timed out after {timeout_seconds} seconds; "
                f"result details were written to {self.result_path}."
            )
        if self.returncode:
            raise KernelExitError(provider, self)


class KernelExitError(RuntimeError):
    def __init__(self, provider: str, result: CliRunResult) -> None:
        self.result = result
        super().__init__(
            f"{provider} CLI failed with exit code {result.returncode}; result details were written to {result.result_path}."
        )


def record_preflight(provider: str, result_path: Path, preflight: dict[str, Any]) -> None:
    suffix = result_path.name.removeprefix(f"{provider}-run-")
    text = json_text(preflight, ensure_ascii=True)
    atomic_write_text(result_path.with_name(f"{provider}-provider-preflight-{suffix}"), text)
    atomic_write_text(result_path.with_name(f"latest-{provider}-provider-preflight.json"), text)
    if not preflight["ok"]:
        diagnostics = "; ".join(str(item) for item in preflight["diagnostics"])
        raise ValueError(f"{provider.title()} provider/config preflight failed: {diagnostics}")


def reserve_run_paths(provider: str, output_dir: Path, timestamp: str) -> tuple[Path, Path, Path]:
    for index in range(1000):
        suffix = timestamp if index == 0 else f"{timestamp}-{index:03d}"
        task = output_dir / f"{provider}-task-{suffix}.md"
        message = output_dir / f"{provider}-last-message-{suffix}.md"
        receipt = output_dir / f"{provider}-run-{suffix}.json"
        occupied = (
            message, receipt, receipt.with_suffix(".patch"), receipt.with_suffix(".staged.patch"),
            receipt.with_suffix(".conflicts.pyz"),
        )
        if any(path.exists() for path in occupied):
            continue
        try:
            task.touch(exist_ok=False)
        except FileExistsError:
            continue
        return task, message, receipt
    raise RuntimeError(f"Could not allocate unique {provider.title()} run artifact paths for timestamp {timestamp}")


def timeout_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return "" if value is None else str(value)


def tail_text(value: str, *, limit: int = 4000) -> str:
    return value if len(value) <= limit else value[-limit:]
