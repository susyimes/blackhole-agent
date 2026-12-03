"""Share a paid route's billing refusal between proposal and mutation processes."""

import json
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

from blackhole_agent.file_guard import try_file_guard
from blackhole_agent.kernel_health import (
    breaker_status, load_health_file, mark_kernel_success, persist_health_file, trip_kernel,
)
from blackhole_agent.kernels.codex_usage import codex_usage_limit
from blackhole_agent.kernels.run_receipt import CliRunResult, KernelExitError
from blackhole_agent.proposal_synthesis import stable_hash

BILLING_DIRECTORY = ".provider-billing"
_BILLING = re.compile(
    r"\b402\s+Payment Required\b|\b(?:HTTP[_ ]?status|status(?: code)?)['\"]?\s*[:=]?\s*402\b"
    r"|\busage balance exhausted\b|\binsufficient_quota\b", re.IGNORECASE,
)


class GrowthProviderDeferred(RuntimeError):
    """The requested provider process was never launched."""


def _billing_refusal(result: CliRunResult) -> bool:
    if _BILLING.search(result.stderr_tail):
        return True
    # stdout also carries normal assistant messages and tool output. Only a provider error counts.
    for raw in (result.stdout_tail, *result.stdout_tail.splitlines()):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in ("error", "turn.failed") and _BILLING.search(str(event)):
            return True
    return False


def growth_route(kernel: str, model: str | None, profile: str | None) -> dict[str, str]:
    return {"kernel": kernel, "model": model or "", "profile": (profile or "") if kernel == "codex" else ""}


@contextmanager
def growth_provider_attempt(output: Path, kernel: str, model: str | None, profile: str | None) -> Iterator[None]:
    path = output / BILLING_DIRECTORY / (stable_hash(growth_route(kernel, model, profile)) + ".json")
    with ExitStack() as stack:
        health = load_health_file(path)
        breaker = health.kernels.get(kernel)
        status = breaker_status(breaker)
        if status == "half_open":
            lease = try_file_guard(path.with_suffix(".trial"))
            if lease is None:
                raise GrowthProviderDeferred(f"{kernel} deferred while a billing recovery attempt is running")
            stack.enter_context(lease)
            health = load_health_file(path)
            breaker = health.kernels.get(kernel)
            status = breaker_status(breaker)
        if breaker and status == "open":
            raise GrowthProviderDeferred(f"{kernel} deferred until {breaker.cooldown_until} after billing refusal")
        try:
            yield
        except KernelExitError as error:
            result = error.result
            notice, retry_at = "", None
            if kernel == "codex":
                notice, retry_at = codex_usage_limit(result.stdout_tail, result.stderr_tail)
            if notice or _billing_refusal(result):
                receipt = result.result_path.relative_to(output).as_posix()
                trip_kernel(health, kernel, "quota_exhausted", receipt, retry_at=retry_at)
                persist_health_file(path, health)
            raise
        else:
            if breaker and breaker.state != "closed":
                mark_kernel_success(health, kernel)
                persist_health_file(path, health)
