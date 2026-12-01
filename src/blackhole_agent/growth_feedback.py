"""Attribute local supervisor health decisions to the sources cited by their plans."""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path


_EVIDENCE_URL = re.compile(r"https://github\.com/([a-z0-9-]+)/([a-z0-9_.-]+)(?:[/?#].*)?", re.I | re.ASCII)


def _records(directory: Path, prefix: str) -> Iterator[tuple[str, dict]]:
    for path in directory.glob(f"{prefix}*.json"):
        try:
            record = json.loads(path.read_bytes())
        except (FileNotFoundError, IsADirectoryError, ValueError):
            continue  # An archive can be incomplete while the supervisor is writing it.
        if isinstance(record, dict):
            yield path.stem[len(prefix):], record


def _decision(record: dict) -> str | None:
    promotion = record.get("promotion_result")
    head = record.get("finish_head")
    if not isinstance(promotion, dict) or promotion.get("attempted") is not True:
        return None
    if promotion.get("protected_paths_blocked") or record.get("timed_out") or record.get("returncode", 0):
        return None
    if not isinstance(head, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head):
        return None
    if promotion.get("candidate_head") != head or promotion.get("candidate_branch") != record.get("finish_branch"):
        return None
    pre, post = (promotion.get(key) for key in ("health_checks", "post_merge_health_checks"))
    if not isinstance(pre, list) or not pre or not isinstance(post, list):
        return None
    codes = [check.get("returncode") if isinstance(check, dict) else None for check in pre + post]
    if any(type(code) is not int for code in codes):
        return None
    failure = next((code for code in codes if code), None)
    if failure is not None and promotion.get("promoted") is False and promotion.get("returncode") == failure:
        return "failed"
    if failure is None and promotion.get("promoted") is True and post and promotion.get("target_after") == head:
        return "validated"
    return None


def _plan_source(plan: dict) -> str | None:
    proposals = plan.get("proposals")
    if not isinstance(proposals, list) or not proposals or not plan.get("source_digest_id"):
        return None
    repos = set()
    for proposal in proposals:
        urls = proposal.get("evidence_urls") if isinstance(proposal, dict) else None
        if not isinstance(urls, list) or not urls:
            return None
        for url in urls:
            match = _EVIDENCE_URL.fullmatch(url) if isinstance(url, str) else None
            if not match or match[2] in {".", ".."}:
                return None
            repos.add(f"{match[1]}/{match[2]}".casefold())
    return repos.pop() if len(repos) == 1 else None


def promotion_outcomes(history: Path, growth: Path) -> dict[str, dict[str, int]]:
    """Fold immutable archives by checkout and branch. Re-reading yields the same counts."""
    decisions = defaultdict(Counter)
    for pass_id, record in _records(history, "supervisor-pass-"):
        if record.get("pass_id") == pass_id and (outcome := _decision(record)):
            key = record.get("cwd"), record.get("finish_branch")
            if all(isinstance(part, str) and part for part in key):
                decisions[key][outcome] += 1
    sources = defaultdict(set)
    if decisions:
        for _, plan in _records(growth, "self-evolution-plan-"):
            key = plan.get("repo_path"), plan.get("branch_name")
            if all(isinstance(part, str) for part in key) and key in decisions:
                sources[key].add(_plan_source(plan))
    totals = defaultdict(Counter)
    for key, repos in sources.items():
        if len(repos) == 1 and None not in repos:
            totals[next(iter(repos))].update(decisions[key])
    return {repo: {"validated": counts["validated"], "failed": counts["failed"]} for repo, counts in totals.items()}


def promotion_bias(outcomes: dict | None) -> float:
    """Signed success rate with one prior success and one prior failure."""
    if not isinstance(outcomes, dict):
        return 0.0
    validated, failed = outcomes.get("validated", 0), outcomes.get("failed", 0)
    if any(type(count) is not int or count < 0 for count in (validated, failed)):
        return 0.0
    return (validated - failed) / (validated + failed + 2)
