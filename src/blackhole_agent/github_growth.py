"""GitHub trend intake and rollback-backed local evolution."""

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import zlib
from contextlib import ExitStack
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache, partial
from itertools import chain
from pathlib import Path
from typing import Any, Iterator, NamedTuple
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import requests
import typer
from rich.console import Console

from blackhole_agent.deferred_growth import (
    DeferredPlan, claim_growth_checkout, clean_plan_base, resume_deferred_plan, save_deferred_plan,
)
from blackhole_agent.experience_fuel import harvest_experience, merge_experience_into_proposals
from blackhole_agent.file_guard import atomic_write_json, atomic_write_text, json_text
from blackhole_agent.git_mirror import GitMirror, InvalidGitMirror
from blackhole_agent.github_event_pages import UnmatchedEventPage, discard_partial_page_writes, get_event_page
from blackhole_agent.github_quota import FeedBacklog, GitHubQuota
from blackhole_agent.github_webhooks import archive_lines, archive_overlaps_output, serve_webhooks
from blackhole_agent.growth_billing import BILLING_DIRECTORY, GrowthProviderDeferred, growth_provider_attempt, growth_route
from blackhole_agent.growth_feedback import promotion_bias, promotion_outcomes
from blackhole_agent.growth_recovery import prepare_edit_recovery
from blackhole_agent.intake_publication import PublishBatch, intake_writer, next_digest_archive, published_memory_history
from blackhole_agent.kernels.codex_cli import CodexCliConfig, CodexCliKernel
from blackhole_agent.kernels.grok_cli import GrokCliConfig, GrokCliKernel, normalize_grok_sandbox
from blackhole_agent.kernels.kimi_cli import KimiCliConfig, KimiCliKernel, KimiCliRunResult
from blackhole_agent.persona import render_persona_layer
from blackhole_agent.soul import SoulSnapshot, read_soul_snapshot, render_soul_layer
from blackhole_agent.protected_paths import PROTECTED_PATH_INSTRUCTION
from blackhole_agent.proposal_synthesis import (
    DEFAULT_PROPOSAL_MODE,
    PR_ACTIVITY_EVENT_KINDS,
    PROPOSAL_MODES,
    REVIEW_ACTIVITY_EVENT_KINDS,
    build_proposal_evidence_package,
    rejected_review,
    render_proposal_synthesis_prompt,
    review_llm_proposal_response,
    stable_hash,
    validate_proposal_mode,
    write_context_budget_preflight_artifact,
    write_proposal_synthesis_artifacts,
)
from blackhole_agent.self_model import (
    DEFAULT_SELF_MODEL_PATH,
    SelfModelSnapshot,
    read_self_model_snapshot,
    write_self_model_snapshot,
)

_HELP_TEXT = """Discover public GitHub trends and turn them into reviewable growth proposals.

By default the command discovers recently created public repositories that are
gaining attention, then writes local digest/state files. Pass `--repos` to use a
manual repository list instead. With `--evolution-mode plan` it turns signals
into a concrete self-improvement task. With `--evolution-mode codex` it creates
a branch and asks the local Codex CLI kernel to modify this repository locally.
"""

DEFAULT_TOPICS = (
    "agent",
    "automation",
    "benchmark",
    "blackhole",
    "bug",
    "codex",
    "config",
    "github",
    "release",
    "security",
    "skill",
    "skills",
    "test",
    "tool integration",
    "workflow",
)


class EventRoute(NamedTuple):
    proposal_kind: str
    action: str


_ISSUE_ROUTE = EventRoute("follow_up_issue", "turn the issue signal into a focused hypothesis and validation checklist")
_REVIEW_ROUTE = EventRoute("test", "treat repeated pull request review activity as supporting evidence for local validation or test changes")
_DEFAULT_ROUTE = EventRoute("no_action", "capture the lesson as a proposal; do not mutate the project automatically")
_EVENT_ROUTES = {
    "IssuesEvent": _ISSUE_ROUTE,
    "IssueCommentEvent": _ISSUE_ROUTE,
    **dict.fromkeys(REVIEW_ACTIVITY_EVENT_KINDS, _REVIEW_ROUTE),
    "PullRequestEvent": EventRoute("code_patch", "compare the pull request approach with local agent behavior before drafting a change"),
    "PushEvent": EventRoute("test", "cluster commit messages and keep only patterns with clear test evidence"),
    "GitCommit": EventRoute("follow_up_issue", "inspect the recorded commit before proposing a local change"),
    "ReleaseEvent": EventRoute("documentation", "review release notes for reusable implementation or workflow changes"),
    "RepositoryTrend": EventRoute("follow_up_issue", "review the repository for reusable patterns and turn only one concrete lesson into a validation task"),
}
INTERESTING_EVENT_TYPES = {*_EVENT_ROUTES, "WorkflowRunEvent"}
OFFENSIVE_BEHAVIOR_TERMS = (
    "attack", "attacking", "attacks",
    "backdoor", "credential stuffing", "ddos", "denial of service",
    "exfiltrate", "exfiltration",
    "exploit", "exploitation", "exploiting", "exploits",
    "keylogger", "malware", "offensive", "phishing",
    "privilege escalation", "ransomware", "unauthorized access",
    "weaponize", "weaponized", "weaponizing",
)
PRIVACY_SENSITIVE_TERMS = (
    "api key", "auth token", "credential", "credentials", "password",
    "personal data", "pii", "private chat", "private key",
    "secret", "secrets", "token", "tokens",
)
PRIVACY_LEAKAGE_TERMS = (
    "dump", "dumping", "dumps",
    "exfiltrate", "exfiltrating", "exfiltration",
    "expose", "exposes", "exposing",
    "leak", "leaking", "leaks",
    "log", "logging", "logs",
    "print", "printed", "printing", "prints",
    "publish", "publishes", "publishing",
    "share", "shares", "sharing",
    "upload", "uploading", "uploads",
)
GOVERNANCE_CONTROL_TERMS = (
    "approval", "approvals", "budget", "cost",
    "govern your agents", "governance", "policies", "policy",
    "risky actions", "sandboxing", "spend",
    "tool access", "tool limit", "tool limits", "tool restriction", "tool restrictions",
)
AGENT_HARNESS_VALIDATION_TERMS = (
    "agent harness", "auditability", "coding agent harness",
    "eval suite", "eval suites", "evaluation report", "evaluation reports",
    "model-agnostic", "replay", "replayable", "reproducible",
    "trace", "traces", "validation harness",
)
REMOTE_EXECUTION_TERMS = (
    "cluster", "k8s", "kubeconfig", "kubernetes",
    "pod", "pods", "rbac", "runner", "runners",
    "sandbox", "sandboxes", "service account", "serviceaccount",
)
CAPABILITY_GAP_TERMS = ("dispatch table", "no handler", "provider")
SKILL_ROUTE_TERMS = (
    "agent skill", "agent skills", "codex skill", "codex skills",
    "plugin", "plugins", "skill", "skills",
    "tool integration", "tool integrations", "workflow gate", "workflow gates", "workflow routing",
)
DRAFT_ROLLBACK_REF = "recorded in latest-rollback-point.json when codex mode prepares the branch"
HARD_REVIEW_RISK_FLAGS = {"offensive-behavior", "privacy-leakage"}
VALIDATION_REPORT_REQUIRED_FIELDS = [
    "evidence_urls",
    "pre_adoption_risk_review",
    "local_commands",
    "startup_health_checks",
    "outcomes",
    "rollback_ref",
    "provenance",
    "skipped_capabilities",
    "runtime_capability_changes",
    "completion_requirements",
    "completion_status",
    "adoption_decision",
    "uncertainty",
]
COMPLETED_VALIDATION_OUTCOME_RESULTS = {"adopted", "pass", "passed", "reviewed"}
VALIDATION_REPORT_ADOPTION_STATES = ["draft", "incomplete", "rejected", "adoption-ready"]
# Validation prose uses substring matching, so a singular phrase also matches its plural.
UNIT_TEST_VALIDATION_TERMS = (
    "focused test", "focused validation", "local test", "pytest", "regression test",
    "snapshot test", "test-lane", "test lane", "unit test",
)
LOCAL_FIXTURE_VALIDATION_TERMS = ("local fixture", "small fixture", "smoke fixture", "smoke test", "validation fixture")
COVERAGE_VALIDATION_TERMS = ("coverage",)
PUSH_PATTERN_TEST_EVIDENCE_TERMS = (
    "ci", "coverage", "e2e", "focused test", "focused tests",
    "integration test", "integration tests", "pytest", "regression test", "regression tests",
    "rerun flaky", "smoke test", "smoke tests", "test", "tests", "unit test", "unit tests",
)
PUSH_PATTERN_CLUSTERS = (
    ("test-coverage", ("coverage", "e2e", "integration test", "pytest", "regression test", "smoke test", "test")),
    ("ci-guardrail", ("ci", "workflow", "security scan", "gate", "hook")),
    ("flaky-test-hardening", ("flaky", "rerun", "overflow-render")),
    ("dependency-release-guardrail", ("cooldown", "lockfile", "package-lock", "twine check", "release")),
    ("harness-runtime-reliability", ("harness", "pty", "subprocess", "daemon", "tty")),
)
BYPASS_STYLE_LABELS = {
    "bypass-ci",
    "bypass-validation",
    "ci-bypass",
    "force-merge",
    "no-verify",
    "skip-ci",
    "skip-validation",
}

app = typer.Typer(rich_markup_mode="rich", add_completion=False)
console = Console(highlight=False)


@dataclass(frozen=True)
class GitHubEvent:
    """Normalized GitHub event with only the fields the growth loop needs."""

    id: str
    repo: str
    kind: str
    actor: str
    created_at: str
    title: str
    url: str
    summary: str
    comparison: str = ""


@dataclass(frozen=True)
class GrowthSignal:
    """A filtered event that may be worth turning into an improvement proposal."""

    event_id: str
    repo: str
    kind: str
    title: str
    url: str
    relevance_reason: str
    risk_flags: list[str]
    recommended_action: str
    confidence: float

    def digest_item(self) -> dict[str, Any]:
        return {
            "item_id": self.event_id, "source_url": self.url, "event_kind": self.kind,
            "summary": f"{self.repo}: {self.title}", "relevance_reason": self.relevance_reason,
            "risk_flags": self.risk_flags, "confidence": self.confidence,
        }


@dataclass
class GrowthState:
    """Cursor state for scheduled GitHub intake."""

    seen_event_ids: set[str] = field(default_factory=set)
    last_seen_at_by_repo: dict[str, str] = field(default_factory=dict)
    trend_seen_repositories: set[str] = field(default_factory=set)
    trend_last_stars_by_repo: dict[str, int] = field(default_factory=dict)
    last_poll_at_by_repo: dict[str, str] = field(default_factory=dict)
    trend_watchlist: dict[str, Any] = field(default_factory=dict)
    trend_details_by_repo: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_pushes: list[tuple[str, GitHubEvent]] = field(default_factory=list)
    partial_poll_anchors: dict[str, str] = field(default_factory=dict)
    displaced_trends: dict[str, dict] = field(default_factory=dict)
    mirror_cursors: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GrowthState":
        return cls(
            seen_event_ids=set(data.get("seen_event_ids", [])),
            last_seen_at_by_repo=dict(data.get("last_seen_at_by_repo", {})),
            last_poll_at_by_repo=dict(data.get("last_poll_at_by_repo", {})),
            partial_poll_anchors=dict(data.get("partial_poll_anchors", {})),
            pending_pushes=[(scope, GitHubEvent(**row)) for scope, row in data.get("pending_pushes", [])],
            trend_watchlist=data["trend_watchlist"] if isinstance(data.get("trend_watchlist"), dict) else {},
            trend_details_by_repo=deepcopy(data.get("trend_details_by_repo", {})),
            displaced_trends=deepcopy(data.get("displaced_trends", {})),
            mirror_cursors=dict(data.get("mirror_cursors", {})),
            trend_seen_repositories=set(data.get("trend_seen_repositories", [])),
            trend_last_stars_by_repo={
                str(repo): int(stars) for repo, stars in dict(data.get("trend_last_stars_by_repo", {})).items()
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seen_event_ids": sorted(self.seen_event_ids),
            "last_seen_at_by_repo": dict(sorted(self.last_seen_at_by_repo.items())),
            "last_poll_at_by_repo": dict(sorted(self.last_poll_at_by_repo.items())),
            "partial_poll_anchors": dict(sorted(self.partial_poll_anchors.items())),
            "trend_seen_repositories": sorted(self.trend_seen_repositories),
            "trend_last_stars_by_repo": dict(sorted(self.trend_last_stars_by_repo.items())),
            "trend_watchlist": self.trend_watchlist,
            "trend_details_by_repo": self.trend_details_by_repo,
            **({"displaced_trends": self.displaced_trends} if self.displaced_trends else {}),
            **({"mirror_cursors": self.mirror_cursors} if self.mirror_cursors else {}),
            "pending_pushes": [(scope, asdict(event)) for scope, event in self.pending_pushes],
        }


@dataclass
class GrowthMemory:
    """Small durable memory used to bias future trend selection."""

    version: int = 1
    repositories: dict[str, dict[str, Any]] = field(default_factory=dict)
    topics: dict[str, dict[str, Any]] = field(default_factory=dict)
    lessons: list[dict[str, Any]] = field(default_factory=list)
    theme_window: dict[str, Any] = field(default_factory=dict)
    promotion_outcomes: dict[str, dict[str, int]] = field(default_factory=dict)
    last_digest_id: str | None = ""  # An empty ID starts fresh. None denotes a pre-link memory file.
    displaced_repositories: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GrowthMemory":
        return cls(
            version=int(data.get("version", 1)),
            repositories={str(repo): dict(stats) for repo, stats in dict(data.get("repositories", {})).items()},
            topics={str(topic): dict(stats) for topic, stats in dict(data.get("topics", {})).items()},
            lessons=[dict(lesson) for lesson in data.get("lessons", []) if isinstance(lesson, dict)],
            theme_window=dict(data.get("theme_window") or {}),
            promotion_outcomes=dict(data.get("promotion_outcomes") or {}),
            last_digest_id=data.get("last_digest_id"),
            displaced_repositories=deepcopy(data.get("displaced_repositories", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "repositories": dict(sorted(self.repositories.items())),
            "topics": dict(sorted(self.topics.items())),
            "lessons": self.lessons,
            "theme_window": dict(self.theme_window),
            "promotion_outcomes": self.promotion_outcomes,
            "last_digest_id": self.last_digest_id,
            **({"displaced_repositories": self.displaced_repositories} if self.displaced_repositories else {}),
        }

    def bind_search(self, source: dict) -> None:
        if source.get("kind") == "github_trending_repositories":
            _bind_repository_names(self.repositories, self.displaced_repositories, source.get("repositories") or [])


@dataclass(frozen=True)
class CapabilityThemeWindow:
    """A cross-run capability focus carried into self-evolution tasks."""

    schema_version: int
    theme_id: str
    title: str
    capability_slice: str
    started_at: str
    updated_at: str
    target_passes: int
    planned_passes: int
    status: str
    proposal_ids: list[str]
    evidence_urls: list[str]
    previous_theme_id: str = ""


DEFAULT_THEME_WINDOW_TARGET_PASSES = 4

CAPABILITY_THEME_CATALOG: dict[str, dict[str, Any]] = {
    "runner-harness-control": {
        "title": "Runner and harness control plane",
        "keywords": (
            "harness",
            "runner",
            "workflow",
            "e2e",
            "workspace",
            "interrupt",
            "replay",
            "subagent",
            "tool_call",
            "tool-result",
            "policy ask",
            "approval",
            "push delivery",
        ),
        "capability_slice": (
            "Make one runner workflow legible end to end: intake, mid-flight state, recovery, replay, "
            "and report artifacts."
        ),
    },
    "provider-runtime-control": {
        "title": "Provider and runtime preflight control",
        "keywords": (
            "provider",
            "preflight",
            "config",
            "openai",
            "google",
            "claude",
            "auth",
            "permission",
            "model",
            "base url",
        ),
        "capability_slice": (
            "Turn provider and runtime configuration problems into body-free diagnostics, recovery hints, "
            "and locally replayable validation."
        ),
    },
    "skill-route-discovery": {
        "title": "Skill route discovery",
        "keywords": ("skill", "route", "discovery", "lane", "registry"),
        "capability_slice": (
            "Convert skill and route evidence into bounded local lanes that can be validated before activation."
        ),
    },
    "supervisor-activation": {
        "title": "Supervisor activation and recovery",
        "keywords": ("supervisor", "restart", "activation", "worktree", "process", "cleanup", "codex cli"),
        "capability_slice": (
            "Make supervisor wakes, candidate worktrees, promotion, push, restart, and rollback visibly recoverable."
        ),
    },
    "upstream-evidence-capability": {
        "title": "Upstream evidence to capability",
        "keywords": ("upstream", "omnigent", "release", "triage", "watchlist", "trend"),
        "capability_slice": (
            "Translate public agent-ecosystem signals into one local capability step rather than another isolated note."
        ),
    },
}

DEFAULT_CAPABILITY_THEME = {
    "title": "Controller capability slice",
    "capability_slice": (
        "Advance one coherent controller capability until it has behavior, tests, artifacts, and operator-facing docs."
    ),
}


@dataclass(frozen=True)
class TrendingRepository:
    """Repository metadata returned by GitHub repository search."""

    full_name: str
    html_url: str
    description: str
    language: str | None
    stargazers_count: int
    forks_count: int
    open_issues_count: int
    created_at: str
    updated_at: str
    pushed_at: str
    topics: list[str]
    id: int | None = None

    @classmethod
    def from_search_item(cls, item: dict[str, Any]) -> "TrendingRepository":
        return cls(
            full_name=str(item.get("full_name") or ""),
            html_url=str(item.get("html_url") or ""),
            description=_compact(item.get("description") or ""),
            language=item.get("language"),
            stargazers_count=int(item.get("stargazers_count") or 0),
            forks_count=int(item.get("forks_count") or 0),
            open_issues_count=int(item.get("open_issues_count") or 0),
            created_at=str(item.get("created_at") or ""),
            updated_at=str(item.get("updated_at") or ""),
            pushed_at=str(item.get("pushed_at") or ""),
            topics=[str(topic) for topic in item.get("topics") or []],
            id=item["id"] if type(item.get("id")) is int and item["id"] > 0 else None,
        )


@dataclass(frozen=True)
class GitHubTrendConfig:
    """Controls the GitHub repository search used to approximate public trends."""

    query: str = ""
    window_days: int = 7
    min_stars: int = 25
    limit: int = 10
    sort: str = "stars"
    order: str = "desc"
    include_forks: bool = False


@dataclass(frozen=True)
class GitHubTrendSearchResult:
    """Repositories discovered by one trend search."""

    query: str
    sort: str
    order: str
    window_days: int
    min_stars: int
    repositories: list[TrendingRepository]
    total_count: int
    incomplete_results: bool
    request_scope: str = field(default="", repr=False, compare=False)


@dataclass
class EventBatch:
    repos: list[str]
    events: list[GitHubEvent]
    source: dict[str, Any] | None
    failures: list[dict[str, str]] = field(default_factory=list)
    backlog_updates: list[tuple[Path, str]] = field(default_factory=list)
    retry_at: float = 0


@dataclass(frozen=True)
class DigestWriteResult:
    """Paths written by one intake pass."""

    digest: dict[str, Any]
    json_path: Path
    markdown_path: Path
    state_path: Path
    memory_path: Path
    retry_at: float = 0


@dataclass(frozen=True)
class SelfEvolutionPlan:
    """A coherent task that the selected local CLI kernel can run against this checkout."""

    generated_at: str
    repo_path: str
    branch_name: str
    self_model_path: str
    self_model_before: SelfModelSnapshot
    task: str
    proposals: list[dict[str, Any]]
    source_digest_id: str
    source_digest_generated_at: str
    capability_theme_window: dict[str, Any] = field(default_factory=dict)
    upstream_evidence_capability_step: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SelfEvolutionRunResult:
    """Result of invoking the selected CLI kernel on a self-evolution task."""

    command: list[str]
    returncode: int
    task_path: Path
    last_message_path: Path
    result_path: Path
    branch_name: str
    stdout_tail: str
    stderr_tail: str
    last_message: str


@dataclass(frozen=True)
class RollbackPoint:
    """A local recovery anchor captured before a self-evolution run mutates code."""

    created_at: str
    repo_path: str
    original_branch: str
    original_head: str
    rollback_ref: str
    status_porcelain: str
    restore_commands: list[list[str]]
    recovery_workspace: str = ""


_TRANSPORT_ERRORS = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
                     requests.exceptions.ContentDecodingError)


class GitHubUnavailable(RuntimeError):
    """A retryable HTTP response from GitHub."""

    def __init__(self, message: str, request: requests.PreparedRequest | None) -> None:
        super().__init__(message)
        self.request = request


class GitHubRequestRejected(RuntimeError):
    """GitHub returned a permanent HTTP error for this request."""


class GitHubRateLimited(GitHubUnavailable):
    def __init__(self, message: str, request: requests.PreparedRequest | None, retry_at: float) -> None:
        self.retry_at = retry_at
        self.partial_feed = False
        until = datetime.fromtimestamp(retry_at, timezone.utc).isoformat()
        super().__init__(f"{message}. Retry at {until}.", request)


_RETRYABLE_GITHUB_ERRORS = (GitHubUnavailable, UnmatchedEventPage, *_TRANSPORT_ERRORS)


class GitHubEventsClient:
    """Small GitHub REST client for repository trend search and event feeds."""

    def __init__(
        self,
        *,
        token: str | None = None,
        session: requests.Session | None = None,
        api_base_url: str = "https://api.github.com",
        timeout: int = 30,
    ) -> None:
        self._session = session or requests.Session()
        self._api_base_url = api_base_url.rstrip("/")
        self._timeout = timeout
        self._quota = GitHubQuota()
        self._page_directory: Path | None = None
        self._headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "blackhole-agent-github-growth",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    def _for_intake(self, cursor: Path, memory: Path, output: Path) -> "GitHubEventsClient":
        """Bind per-cursor transport state under the intake lock."""
        scope = stable_hash({"cursor": os.path.normcase(cursor.name), "endpoint": self._api_base_url})
        path = cursor.parent / f".github-quota-{scope[:24]}.json"
        pages = cursor.parent / f".github-pages-{scope[:24]}"
        for reserved in (path, pages):
            if any(destination.resolve().is_relative_to(reserved.resolve()) for destination in (cursor, memory, output)):
                raise ValueError(f"Intake output overlaps GitHub transport storage at {reserved}")
        client = copy(self)
        client._quota = GitHubQuota(path)
        # Injected transports keep their own request and authentication semantics.
        if (getattr(self._session.get, "__func__", None) is requests.Session.get
                and getattr(self._session.request, "__func__", None) is requests.Session.request):
            client._page_directory = pages
            discard_partial_page_writes(pages)
        return client

    def _search_scope(self, request: requests.PreparedRequest | None, config: GitHubTrendConfig, query: str) -> str:
        if request is None or not request.url or getattr(self._session, "cert", None):
            return ""  # The sent headers alone cannot identify a client certificate or an opaque transport.
        url = urlsplit(request.url)
        endpoint = url._replace(query="", fragment="").geturl()
        if endpoint != f"{self._api_base_url}/search/repositories":
            return ""
        # Omit the rolling creation date. The settings reproduce it for either poll date.
        params = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True) if (k, v) != ("q", query)]
        return stable_hash({
            "url": endpoint, "params": params, "config": asdict(config),
            "headers": {k.lower(): str(v) for k, v in request.headers.items()},
        })

    def _get_json(
        self, url: str, params: dict[str, Any] | None, failure: str, *, resource: str,
        comparison: bool = False,
    ) -> tuple[requests.Response, Any]:
        retry_at = self._quota.retry_at(resource)
        if retry_at > datetime.now(timezone.utc).timestamp():
            # Watchlist fallback must check the same authenticated request scope, even on a skipped GET.
            request = None
            if resource == "search" and (prepare := getattr(self._session, "prepare_request", None)):
                request = prepare(requests.Request("GET", url, headers=self._headers, params=params))
            raise GitHubRateLimited(f"{failure}: deferred", request, retry_at)
        page = None
        if resource == "core" and not comparison and self._page_directory is not None:
            response, page = get_event_page(self._session, url, params, self._headers, self._timeout, self._page_directory)
        else:
            response = self._session.get(url, headers=self._headers, params=params, timeout=self._timeout, stream=True)
        try:
            status = response.status_code
            headers = getattr(response, "headers", {})
            now = datetime.now(timezone.utc)
            limited = self._quota.observe(resource, status, headers, now)
            if status >= 400:
                message = f"{failure}: HTTP {status}"
                request = getattr(response, "request", None)
                if limited:
                    raise GitHubRateLimited(message, request, max(self._quota.retry_at(resource), now.timestamp()))
                if status == 408 or 500 <= status < 600:
                    raise GitHubUnavailable(message, request)
                raise GitHubRequestRejected(message)
            if comparison:
                # Compare responses may include large patches. Only commit subjects enter the digest.
                body = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    body.extend(chunk)
                    if len(body) > 4 * 1024 * 1024:
                        return response, None
                try:
                    return response, json.loads(body)
                except (ValueError, RecursionError):
                    return response, None
            return response, page.decode(response) if page is not None else response.json()
        except _TRANSPORT_ERRORS as error:
            # Requests can lose the associated request when the body is interrupted after headers.
            if error.request is None:
                error.request = getattr(response, "request", None)
            raise
        finally:
            if close := getattr(response, "close", None):
                close()

    def push_scope(self, event: GitHubEvent) -> str:
        """Bind deferred work to the same endpoint and authenticated request."""
        prepare = getattr(self._session, "prepare_request", None)
        if not prepare or getattr(self._session, "cert", None):
            return ""
        url = f"{self._api_base_url}/repos/{event.repo}/compare/{event.comparison}"
        request = prepare(requests.Request("GET", url, headers=self._headers))
        return stable_hash({"url": request.url, "headers": {k.lower(): str(v) for k, v in request.headers.items()}})

    def compare_push(self, event: GitHubEvent) -> GitHubEvent:
        base, head = event.comparison.split("...")
        url = f"{self._api_base_url}/repos/{event.repo}/compare/{event.comparison}"
        try:
            _, data = self._get_json(url, None, f"GitHub compare failed for {event.repo}", resource="core", comparison=True)
        except GitHubRequestRejected:
            return event
        if not isinstance(data, dict) or data.get("status") not in ("ahead", "diverged"):
            return event
        commits = data.get("commits")
        base_commit = data.get("base_commit")
        if (not isinstance(base_commit, dict) or base_commit.get("sha") != base or not isinstance(commits, list)
                or not commits or not isinstance(commits[-1], dict) or commits[-1].get("sha") != head):
            return event
        subjects = []
        for row in commits[-20:]:
            commit = row.get("commit") if isinstance(row, dict) else None
            message = commit.get("message") if isinstance(commit, dict) else None
            if not isinstance(message, str) or not (subject := _compact(message.partition("\n")[0])):
                return event
            subjects.append(subject[:240])
        return replace(event, title=f"{event.title}: {subjects[-1]}", summary="; ".join(subjects))

    def list_repository_events(self, repo: str, *, per_page: int = 100) -> list[dict[str, Any]]:
        """Read all pages, carrying completed pages on transient failures for scheduled intake."""
        if per_page < 1 or per_page > 100:
            raise ValueError("per_page must be between 1 and 100")
        owner, name = parse_repo_spec(repo)
        url: str | None = f"{self._api_base_url}/repos/{owner}/{name}/events"
        params: dict[str, int] | None = {"per_page": per_page}
        events: list[dict[str, Any]] = []
        while url:
            try:
                response, payload = self._get_json(url, params, f"GitHub events request failed for {repo}", resource="core")
            except _RETRYABLE_GITHUB_ERRORS as error:
                if isinstance(error, GitHubRateLimited):
                    error.partial_feed = params is None
                error.partial_events = events
                raise
            if not isinstance(payload, list):
                raise RuntimeError(f"GitHub events request failed for {repo}: expected a JSON list")
            events.extend(payload)
            url = (getattr(response, "links", {}) or {}).get("next", {}).get("url")
            params = None
        return events

    def search_trending_repositories(
        self,
        config: GitHubTrendConfig,
        *,
        now: datetime | None = None,
    ) -> GitHubTrendSearchResult:
        if config.limit < 1 or config.limit > 100:
            raise ValueError("trend limit must be between 1 and 100")
        if config.window_days < 1:
            raise ValueError("trend window days must be at least 1")
        if config.min_stars < 0:
            raise ValueError("trend min stars cannot be negative")
        if config.sort not in {"stars", "forks", "updated"}:
            raise ValueError("trend sort must be one of: stars, forks, updated")
        if config.order not in {"asc", "desc"}:
            raise ValueError("trend order must be one of: asc, desc")

        query = build_trending_repository_query(config, now=now)
        response, payload = self._get_json(
            f"{self._api_base_url}/search/repositories",
            {"q": query, "sort": config.sort, "order": config.order, "per_page": config.limit},
            "GitHub trend search failed", resource="search",
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise RuntimeError("GitHub trend search failed: expected a JSON object with an items list")
        repositories = [TrendingRepository.from_search_item(item) for item in payload["items"]]
        repositories = [repo for repo in repositories if repo.full_name]
        return GitHubTrendSearchResult(
            query=query,
            sort=config.sort,
            order=config.order,
            window_days=config.window_days,
            min_stars=config.min_stars,
            repositories=repositories,
            total_count=int(payload.get("total_count") or 0),
            incomplete_results=bool(payload.get("incomplete_results") or False),
            request_scope=self._search_scope(getattr(response, "request", None), config, query),
        )


def build_trending_repository_query(config: GitHubTrendConfig, *, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    created_since = (now - timedelta(days=config.window_days)).date()
    return build_trending_repository_query_for_date(config, created_since=created_since)


def build_trending_repository_query_for_date(config: GitHubTrendConfig, *, created_since: date) -> str:
    terms = [config.query.strip()] if config.query.strip() else []
    terms.append(f"created:>={created_since.isoformat()}")
    if config.min_stars > 0:
        terms.append(f"stars:>={config.min_stars}")
    if not config.include_forks:
        terms.append("fork:false")
    return " ".join(terms)


def parse_repo_spec(repo: str) -> tuple[str, str]:
    parts = [part.strip() for part in repo.split("/") if part.strip()]
    if len(parts) != 2:
        raise ValueError(f"Repository must be in owner/name form: {repo}")
    return parts[0], parts[1]


def parse_comma_separated(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def load_state(path: Path) -> GrowthState:
    if not path.exists():
        return GrowthState()
    return GrowthState.from_dict(json.loads(path.read_text(encoding="utf-8")))


def load_memory(path: Path, *, latest: Path | None = None) -> GrowthMemory:
    if not path.exists():
        return GrowthMemory()
    memory = GrowthMemory.from_dict(json.loads(path.read_bytes()))
    if memory.last_digest_id is None and latest is not None:
        # On upgrade the previous publication already identifies the end of the legacy prefix.
        try:
            previous = json.loads(latest.read_bytes())
        except (OSError, ValueError):
            return memory
        if isinstance(previous, dict) and isinstance(previous.get("digest_id"), str):
            memory.last_digest_id = previous["digest_id"]
    return memory


def _learn_from_digest(memory: GrowthMemory, digest: dict[str, Any], *, lesson_limit: int,
                      legacy_trends: bool = False) -> None:
    generated_at = str(digest.get("generated_at") or "")
    source = digest.get("source") or {}
    memory.bind_search(source)
    failures = digest.get("event_fetch_errors", [])
    if source.get("kind") in {"github_cached_watchlist", "github_deferred_search"}:
        failures = source.get("event_fetch_errors", [])
    failed = {row["repo"] for row in failures}
    for repo in digest.get("repositories", []):
        if repo not in failed:
            touch_memory_stats(memory.repositories, str(repo), generated_at=generated_at)
    trend_ids = set()
    for item in digest.get("items", []):
        if not legacy_trends and item.get("event_kind") == "RepositoryTrend" and item.get("item_id"):
            trend_ids.add(item["item_id"])
        repo = repo_from_digest_summary(str(item.get("summary") or ""))
        if repo:
            touch_memory_stats(memory.repositories, repo, generated_at=generated_at, useful_increment=1)
        for topic in topics_from_relevance(str(item.get("relevance_reason") or "")):
            touch_memory_stats(memory.topics, topic, generated_at=generated_at, useful_increment=1)
    digest_id = str(digest.get("digest_id") or "")
    learned = {str(lesson.get("lesson_id")): lesson.get("source_digest_id") for lesson in memory.lessons}
    for proposal in digest.get("proposals", []):
        proposal_id = str(proposal.get("proposal_id") or "")
        # An interpreter can reuse a proposal name for different observed changes.
        trend_refs = sorted(trend_ids.intersection(proposal.get("evidence_refs") or []))
        lesson_id = f"{proposal_id}#{','.join(trend_refs)}" if trend_refs else proposal_id
        # Older memories used the bare proposal ID even for interpreted trends.
        if not proposal_id or lesson_id in learned or learned.get(proposal_id) == digest_id:
            continue
        memory.lessons.append(
            {
                "lesson_id": lesson_id,
                "proposal_id": proposal_id,
                "source_digest_id": digest_id,
                "generated_at": generated_at,
                "kind": proposal.get("kind", "no_action"),
                "summary": proposal.get("summary", ""),
                "evidence_urls": proposal.get("evidence_urls", []),
                "outcome": "proposed",
                "confidence": proposal.get("confidence"),
            }
        )
        learned[lesson_id] = digest_id
    if len(memory.lessons) > lesson_limit:
        memory.lessons = memory.lessons[-lesson_limit:]
    memory.last_digest_id = digest_id


def update_memory_from_digest(memory: GrowthMemory, digest: dict[str, Any], *, lesson_limit: int = 200) -> None:
    if memory.last_digest_id is not None:
        digest["memory_parent_digest_id"] = memory.last_digest_id or None
    _learn_from_digest(memory, digest, lesson_limit=lesson_limit)
    memory.theme_window = build_capability_theme_window(
        digest.get("proposals", []),
        previous_window=memory.theme_window,
        generated_at=str(digest.get("generated_at") or ""),
    )
    if memory.theme_window:
        digest["capability_theme_window"] = dict(memory.theme_window)
    attach_upstream_evidence_capability_step(digest)
    attach_evolution_route_surface(digest)


def _refresh_promotion_feedback(memory: GrowthMemory, output: Path, history: Path | None) -> None:
    archive = output.resolve()
    if history is None and archive.name.casefold() == "growth" and any(archive.parent.glob("supervisor-pass-*.json")):
        history = archive.parent
    if history is not None:
        if not history.is_dir():
            raise ValueError(f"Supervisor history directory does not exist: {history}")
        memory.promotion_outcomes = promotion_outcomes(history, output)


def rebuild_growth_memory(output: Path, cursor: Path, destination: Path, history: Path | None = None) -> dict:
    """Rebuild one intake's derived memory offline under the same lock as a live poll."""
    if not output.is_dir():
        raise ValueError(f"Growth archive directory does not exist: {output}")
    target = destination.resolve()
    reserved = (cursor, cursor.with_name(cursor.name + ".guard"), cursor.with_name(f".{cursor.name}.intake.json"),
                cursor.with_name(f".{cursor.name}.deferred-feeds.json"), output / "state.json",
                output / "latest.json", output / "latest.md")
    entry = destination.parent.resolve() / destination.name
    archives = output.glob("github-growth-digest-*")
    if (target in {p.resolve() for p in reserved} or target.is_relative_to((output / BILLING_DIRECTORY).resolve())
            or (entry.parent == output.resolve() and entry.match("github-growth-digest-*"))
            or any(p.is_symlink() and p.resolve() == target for p in archives)):
        raise ValueError(f"Memory destination overlaps intake storage: {destination}")
    with intake_writer(output, cursor, destination):
        memory = GrowthMemory()
        count = 0
        for digest in published_memory_history(output):
            source = digest.get("source") or {}
            # Pre-revision trend observations used bare proposal IDs as lesson IDs.
            legacy = (source.get("kind") == "github_trending_repositories"
                      and not any("changed_fields" in row for row in source["repositories"]))
            _learn_from_digest(memory, digest, lesson_limit=200, legacy_trends=legacy)
            memory.theme_window = dict(digest.get("capability_theme_window") or {})
            count += 1
        _refresh_promotion_feedback(memory, output, history)
        atomic_write_json(destination, memory.to_dict())
    return {"ok": True, "digests_replayed": count, "lessons": len(memory.lessons), "memory_path": str(destination)}


def build_capability_theme_window(
    proposals: list[dict[str, Any]],
    *,
    previous_window: dict[str, Any] | None = None,
    generated_at: str = "",
    target_passes: int = DEFAULT_THEME_WINDOW_TARGET_PASSES,
) -> dict[str, Any]:
    """Return the active cross-run capability theme for this planning pass."""

    if not proposals:
        return dict(previous_window or {})
    now = generated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    previous = previous_window or {}
    previous_theme_id = str(previous.get("theme_id") or "")
    previous_target = int(previous.get("target_passes") or target_passes)
    previous_passes = int(previous.get("planned_passes") or 0)
    if previous_theme_id and previous.get("status") == "active" and previous_passes < previous_target:
        theme_id, target_passes, passes = previous_theme_id, previous_target, previous_passes + 1
        previous_theme_id = str(previous.get("previous_theme_id") or "")
    else:
        theme_id, passes = classify_capability_theme(proposals), 1
        previous = {}
    entry = CAPABILITY_THEME_CATALOG.get(theme_id, DEFAULT_CAPABILITY_THEME)
    ids = (proposal.get("proposal_id") for proposal in proposals)
    urls = (url for proposal in proposals for url in proposal.get("evidence_urls", []))
    return asdict(CapabilityThemeWindow(
        schema_version=1, theme_id=theme_id, previous_theme_id=previous_theme_id,
        title=str(previous.get("title") or entry["title"]),
        capability_slice=str(previous.get("capability_slice") or entry["capability_slice"]),
        started_at=str(previous.get("started_at") or now), updated_at=now,
        target_passes=target_passes, planned_passes=passes, status="active" if passes < target_passes else "complete",
        proposal_ids=bounded_unique_strings(chain(previous.get("proposal_ids", []), ids)),
        evidence_urls=bounded_unique_strings(chain(previous.get("evidence_urls", []), urls)),
    ))


def classify_capability_theme(proposals: list[dict[str, Any]]) -> str:
    """Classify proposals into a durable capability theme without calling an LLM."""

    fields = ("proposal_id", "kind", "summary", "implementation_scope", "validation_gate", "validation_task")
    text = " ".join(str(proposal.get(key) or "") for proposal in proposals for key in fields).lower()
    scores = {theme: sum(word in text for word in config["keywords"]) for theme, config in CAPABILITY_THEME_CATALOG.items()}
    best_theme_id, best_score = max(scores.items(), key=lambda item: item[1])
    if best_score <= 0:
        return "controller-capability-slice"
    return best_theme_id


def bounded_unique_strings(values: Any, *, limit: int = 12) -> list[str]:
    """Return stable, bounded strings for replay artifacts."""

    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or text in seen:
            continue
        unique.append(text)
        seen.add(text)
        if len(unique) >= limit:
            break
    return unique


def touch_memory_stats(
    table: dict[str, dict[str, Any]],
    key: str,
    *,
    generated_at: str,
    useful_increment: int = 0,
) -> None:
    stats = table.setdefault(key, {})
    stats["seen"] = int(stats.get("seen") or 0) + 1
    stats["useful_signals"] = int(stats.get("useful_signals") or 0) + useful_increment
    stats["validated"] = int(stats.get("validated") or 0)
    stats["failed"] = int(stats.get("failed") or 0)
    stats["last_seen_at"] = generated_at


def repo_from_digest_summary(summary: str) -> str:
    if ": " not in summary:
        return ""
    return summary.split(": ", 1)[0].strip()


def topics_from_relevance(relevance_reason: str) -> list[str]:
    prefix = "matched topics: "
    if not relevance_reason.startswith(prefix):
        return []
    return [topic.strip() for topic in relevance_reason.removeprefix(prefix).split(",") if topic.strip()]


def parse_github_timestamp(value: str) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def normalize_event(repo: str, raw: dict[str, Any]) -> GitHubEvent:
    kind = str(raw.get("type") or "UnknownEvent")
    event_id = str(raw.get("id") or f"{repo}:{kind}:{raw.get('created_at', '')}")
    payload = raw.get("payload") or {}
    title, url, summary = _event_text(repo, kind, payload)
    comparison = ""
    if kind == "PushEvent" and not summary and raw.get("public") is True:
        base, head = payload.get("before"), payload.get("head")
        if (all(isinstance(sha, str) and re.fullmatch("[0-9a-fA-F]{40}", sha) and int(sha, 16)
                for sha in (base, head)) and base.lower() != head.lower()):
            comparison = f"{base.lower()}...{head.lower()}"
            url = f"{_repo_url(repo)}/compare/{comparison}"
    return GitHubEvent(
        id=event_id, repo=repo, kind=kind, created_at=str(raw.get("created_at") or ""),
        actor=(raw.get("actor") or {}).get("login") or "", title=title, url=url, summary=summary, comparison=comparison,
    )


class InvalidEventArchive(ValueError):
    """The local event stream could not be imported as one batch."""


def read_event_archives(paths: list[Path], repos: list[str], state: GrowthState) -> list[GitHubEvent]:
    """Select unseen archived IDs without moving a live feed's scan or event timestamp."""
    wanted = {name.casefold(): name for name in repos}
    reserved = {event.id for _, event in state.pending_pushes}
    selected: dict[str, tuple[datetime, GitHubEvent]] = {}
    for path in paths:
        line_number = 0
        try:
            for line_number, line in enumerate(archive_lines(path, wanted, state.seen_event_ids), 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                repo = wanted.get(row["repo"]["name"].casefold())
                if repo is None or row.get("public", True) is not True:
                    continue
                event_id = row["id"]
                if type(event_id) not in (str, int) or not event_id or not str(event_id).strip():
                    raise ValueError("invalid GitHub event ID")
                if not row["type"].strip() or not row["created_at"].strip():
                    raise ValueError("missing event type or timestamp")
                event = normalize_event(repo, row)
                when = parse_github_timestamp(event.created_at)
                if event.id not in state.seen_event_ids and event.id not in reserved:
                    selected.setdefault(event.id, (when, event))
        except (OSError, EOFError, zlib.error, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as error:
            raise InvalidEventArchive(f"Cannot read {path} near line {line_number}: {error}") from error
    state.seen_event_ids.update(selected)
    return [event for _, event in sorted(selected.values(), key=lambda pair: pair[0], reverse=True)]


def select_new_events(
    repo: str,
    raw_events: list[dict[str, Any]],
    state: GrowthState,
    *,
    lookback_hours: int,
    max_events: int | None = None,
    poll_started_at: datetime | None = None,
    first_due_at: str | None = None,
) -> list[GitHubEvent]:
    # Older state files have only the newest event time. Overlap that cursor
    # once, then use the start of the last fully fetched scan, even an empty one.
    checkpoint = (state.last_poll_at_by_repo.get(repo) or state.partial_poll_anchors.get(repo)
                  or state.last_seen_at_by_repo.get(repo) or first_due_at)
    now = poll_started_at or datetime.now(timezone.utc)
    anchor = min(now, parse_github_timestamp(checkpoint)) if checkpoint else now
    since = anchor - timedelta(hours=lookback_hours)
    selected: dict[str, GitHubEvent] = {}
    for raw in raw_events:
        if max_events is not None and len(selected) >= max_events:
            break
        event = normalize_event(repo, raw)
        if event.id not in state.seen_event_ids and parse_github_timestamp(event.created_at) >= since:
            selected.setdefault(event.id, event)
    return list(selected.values())


def update_state(state: GrowthState, events: list[GitHubEvent]) -> None:
    for event in events:
        state.seen_event_ids.add(event.id)
        current = state.last_seen_at_by_repo.get(event.repo)
        if current is None or parse_github_timestamp(event.created_at) > parse_github_timestamp(current):
            state.last_seen_at_by_repo[event.repo] = event.created_at


def trend_repository_to_event(
    repository: TrendingRepository,
    *,
    generated_at: str,
    previous_stars: int | None = None,
    first_seen: bool = True,
    revision: int = 1,
    changes: dict[str, Any] | None = None,
) -> GitHubEvent:
    language = repository.language or "unknown language"
    topics = ", ".join(repository.topics[:6]) if repository.topics else "none"
    star_delta = "unknown" if previous_stars is None else str(repository.stargazers_count - previous_stars)
    title = (
        f"trending repository: {repository.full_name} "
        f"({repository.stargazers_count} stars, {language})"
    )
    for key, value in (changes or {}).items():
        if key == "full_name":
            title += f". Previously {value}"
            continue
        label = {"stargazers_count": "Stars", "pushed_at": "Last push"}.get(
            key, key.removesuffix("_count").replace("_", " ").capitalize(),
        )
        if isinstance(value, list):
            value = ", ".join(value)
        title += f". {label} changed to {value if value not in ('', None) else '(none)'}"
    summary = (
        f"description={repository.description or 'none'}; "
        f"stars={repository.stargazers_count}; forks={repository.forks_count}; "
        f"open_issues={repository.open_issues_count}; star_delta_since_last_run={star_delta}; "
        f"first_seen={first_seen}; created_at={repository.created_at}; pushed_at={repository.pushed_at}; "
        f"topics={topics}"
    )
    return GitHubEvent(
        id=f"trend:{repository.id or repository.full_name}" + (f"@{revision}" if revision > 1 else ""),
        repo=repository.full_name,
        kind="RepositoryTrend",
        actor=repository.full_name.split("/", 1)[0],
        created_at=generated_at,
        title=title,
        url=repository.html_url or _repo_url(repository.full_name),
        summary=summary,
    )


def _bind_repository_names(named: dict, displaced: dict, rows: list[dict]) -> dict[str, str]:
    """Move history by GitHub ID before claiming names, including swaps within one search."""
    names, owners = {}, {}
    for row in rows:
        ident = row.get("id")
        if type(ident) is not int or ident <= 0:
            continue
        name = row["full_name"]
        if names.setdefault(ident, name) != name or owners.setdefault(name.casefold(), ident) != ident:
            raise ValueError("GitHub search returned conflicting repository identities")
    if not names:
        return {}
    for name, record in list(named.items()):
        ident = record.get("id")
        if ident is not None and (names.get(ident, name) != name or owners.get(name.casefold(), ident) != ident):
            displaced[str(ident)] = {"full_name": name, "history": named.pop(name)}
    renamed = {}
    for ident, name in names.items():
        if prior := displaced.pop(str(ident), None):
            named[name] = prior["history"]
            if prior["full_name"] != name:
                renamed[name] = prior["full_name"]
        named.setdefault(name, {})["id"] = ident
    return renamed


def observe_trend_search(
    result: GitHubTrendSearchResult, state: GrowthState, generated_at: str,
) -> tuple[list[GitHubEvent], dict[str, Any]]:
    """Keep the complete search snapshot and emit one event for each observed change."""
    source = asdict(result)
    source.pop("request_scope")
    source.update(kind="github_trending_repositories", discovered_at=generated_at)
    history = state.trend_details_by_repo
    # Older cursors kept stars and first sightings in separate, name-only tables.
    for name in state.trend_seen_repositories:
        history.setdefault(name, {}).setdefault("revision", 1)
    for name, stars in state.trend_last_stars_by_repo.items():
        history.setdefault(name, {})["stargazers_count"] = stars
    renamed = _bind_repository_names(history, state.displaced_trends, source["repositories"])
    events = []
    for repo, row in zip(result.repositories, source["repositories"], strict=True):
        name = repo.full_name
        previous = history.setdefault(name, {})
        first_seen = not previous or previous.keys() == {"id"}
        previous_stars = previous.get("stargazers_count")
        details = {key: row[key] for key in ("description", "language", "forks_count", "open_issues_count", "pushed_at")}
        details["topics"] = sorted(set(repo.topics))
        details["stargazers_count"] = repo.stargazers_count
        changes = {key: value for key, value in details.items() if key in previous and value != previous[key]}
        if name in renamed:
            changes["full_name"] = row["previous_full_name"] = renamed.pop(name)
        if repo.id is None:
            row.pop("id")
        delta = None if previous_stars is None else repo.stargazers_count - previous_stars
        row.update(first_seen=first_seen, star_delta_since_last_run=delta, changed_fields=list(changes))
        revision = previous.get("revision", 0 if first_seen else 1)
        if first_seen or changes:
            revision += 1
            events.append(trend_repository_to_event(
                replace(repo, id=previous.get("id")), generated_at=generated_at, previous_stars=previous_stars,
                first_seen=first_seen, revision=revision, changes=changes,
            ))
        previous.update(details, revision=revision)
    state.trend_seen_repositories = set(history)
    state.trend_last_stars_by_repo = {
        name: row["stargazers_count"] for name, row in history.items() if "stargazers_count" in row
    }
    return events, source


def discover_event_sources(
    github: GitHubEventsClient, config: GitHubTrendConfig, state: GrowthState, now: datetime,
) -> tuple[list[str], list[GitHubEvent], dict[str, Any]]:
    generated_at = now.isoformat().replace("+00:00", "Z")
    try:
        result = github.search_trending_repositories(config, now=now)
    except _RETRYABLE_GITHUB_ERRORS as error:
        saved = state.trend_watchlist
        names = saved.get("repositories")
        scope_for = getattr(github, "_search_scope", None)
        if not scope_for or not saved.get("scope") or not isinstance(names, list):
            raise
        query = build_trending_repository_query(config, now=now)
        if saved["scope"] != scope_for(error.request, config, query):
            raise
        if not all(isinstance(name, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", name) for name in names):
            raise
        try:
            discovered = parse_github_timestamp(saved["discovered_at"])
        except (AttributeError, KeyError, ValueError):
            discovered = datetime.min.replace(tzinfo=timezone.utc)
        if not timedelta(0) <= now - discovered <= timedelta(days=config.window_days):
            raise
        return names, [], {
            "kind": "github_cached_watchlist", "discovered_at": saved["discovered_at"],
            "query": build_trending_repository_query(config, now=discovered),
            "sort": config.sort, "order": config.order, "repositories": [],
            "search_error": str(error) if isinstance(error, GitHubUnavailable) else type(error).__name__,
        }

    names = [repo.full_name for repo in result.repositories]
    events, source = observe_trend_search(result, state, generated_at)
    if not result.incomplete_results:
        state.trend_watchlist = (
            {"scope": result.request_scope, "discovered_at": generated_at, "repositories": names}
            if result.request_scope else {}
        )
    return names, events, source


def extract_growth_signals(events: list[GitHubEvent], *, topics: list[str]) -> list[GrowthSignal]:
    topic_terms = [topic.lower() for topic in topics]
    signals: list[GrowthSignal] = []
    for event in events:
        haystack = f"{event.kind} {event.title} {event.summary}".lower()
        matched_topics = [topic for topic in topic_terms if topic in haystack]
        if event.kind not in INTERESTING_EVENT_TYPES and not matched_topics:
            continue
        risk_flags = detect_risk_flags(haystack)
        if matched_topics:
            relevance = "matched topics: " + ", ".join(sorted(set(matched_topics)))
            confidence = 0.82
        else:
            relevance = f"{event.kind} is useful for observing upstream project movement"
            confidence = 0.62
        signals.append(
            GrowthSignal(
                event_id=event.id,
                repo=event.repo,
                kind=event.kind,
                title=event.title,
                url=event.url,
                relevance_reason=relevance,
                risk_flags=risk_flags,
                recommended_action=recommend_action(event, risk_flags),
                confidence=confidence,
            )
        )
    return signals


def detect_risk_flags(haystack: str) -> list[str]:
    flags = []
    if _word_pattern(OFFENSIVE_BEHAVIOR_TERMS).search(haystack):
        flags.append("offensive-behavior")
    if contains_privacy_leakage_signal(haystack):
        flags.append("privacy-leakage")
    return flags


@lru_cache(maxsize=64)
def _word_pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
    """Scan event text once per rule even when an archive contains thousands of events."""
    return re.compile(r"\b(?:" + "|".join(map(re.escape, terms)) + r")\b")


def contains_risk_term(haystack: str, term: str) -> bool:
    return _word_pattern((term,)).search(haystack) is not None


def is_capability_gap_signal(haystack: str) -> bool:
    if "not in local dispatch table" in haystack:
        return True
    return contains_risk_term(haystack, "web_search") and bool(_word_pattern(CAPABILITY_GAP_TERMS).search(haystack))


def contains_privacy_leakage_signal(haystack: str) -> bool:
    return bool(_word_pattern(PRIVACY_SENSITIVE_TERMS).search(haystack)
                and _word_pattern(PRIVACY_LEAKAGE_TERMS).search(haystack))


def recommend_action(event: GitHubEvent, risk_flags: list[str]) -> str:
    if "offensive-behavior" in risk_flags:
        return "record the offensive-behavior boundary and keep the route review-only"
    if "privacy-leakage" in risk_flags:
        return "record the privacy-leakage boundary and keep sensitive data out of artifacts and runtime changes"
    if risk_flags:
        return "summarize the risk pattern and keep the route reviewable"
    text = f"{event.kind} {event.title} {event.summary}".lower()
    if _word_pattern(GOVERNANCE_CONTROL_TERMS).search(text):
        return "adapt the governance pattern freely when it improves local controller behavior without offensive use or privacy leakage"
    if is_capability_gap_signal(text):
        return "adapt the capability route freely when local validation can cover it"
    if _word_pattern(SKILL_ROUTE_TERMS).search(text):
        return "map skill, workflow, or tool-integration signals to bounded local validation lanes such as documentation, config, tests, or code patches"
    if _word_pattern(REMOTE_EXECUTION_TERMS).search(text):
        return "adapt the runner or remote-execution pattern freely when configured capabilities and validation support it"
    if _word_pattern(AGENT_HARNESS_VALIDATION_TERMS).search(text):
        return "adapt the harness pattern into local behavior, tests, or reports without treating validation as the only outcome"
    return _EVENT_ROUTES.get(event.kind, _DEFAULT_ROUTE).action


def build_digest(
    repos: list[str],
    signals: list[GrowthSignal],
    *,
    state: GrowthState,
    generated_at: str | None = None,
    digest_id_suffix: str = "",
    source: dict[str, Any] | None = None,
    memory: GrowthMemory | None = None,
    proposals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    generated_at = generated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    digest_id = "github-growth-" + generated_at.replace("-", "").replace(":", "").replace("+00:00", "Z")
    digest_proposals = build_proposals(signals, memory=memory) if proposals is None else proposals
    items = [signal.digest_item() for signal in signals]
    if memory and memory.promotion_outcomes:
        for item, signal in zip(items, signals):
            if counts := memory.promotion_outcomes.get(signal.repo.casefold()):
                item["promotion_outcomes"] = dict(counts)
    digest = {
        "digest_id": digest_id + digest_id_suffix,
        "generated_at": generated_at,
        "repositories": repos,
        "cursor": dict(sorted(state.last_seen_at_by_repo.items())),
        "items": items,
        "proposals": digest_proposals,
    }
    upstream_triage = build_upstream_movement_triage(items)
    if upstream_triage["clusters"]:
        digest["upstream_movement_triage"] = upstream_triage
    if source is not None:
        digest["source"] = source
    attach_upstream_evidence_capability_step(digest)
    attach_evolution_route_surface(digest)
    return digest


def build_proposals(
    signals: list[GrowthSignal],
    *,
    memory: GrowthMemory | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    ranked_signals = rank_signals_with_memory(signals, memory=memory)
    for index, signal in enumerate(ranked_signals[:limit], start=1):
        proposal = {
            "proposal_id": f"{signal.event_id}-{index}",
            "proposal_source": "heuristic",
            "kind": classify_proposal_kind(signal),
            "summary": f"Borrow cautiously from {signal.repo}: {signal.title}. {signal.recommended_action}.",
            "evidence_urls": [signal.url] if signal.url else [],
            "risk_flags": signal.risk_flags,
            "implementation_scope": implementation_scope_for_signal(signal),
            "validation_gate": validation_gate_for_signal(signal),
            "validation_task": validation_task_for_signal(signal),
            "requires_approval": False,
        }
        pattern_evidence = push_pattern_evidence_for_signal(signal)
        if pattern_evidence is not None:
            proposal["push_pattern_evidence"] = pattern_evidence
        upstream_evidence = upstream_movement_evidence_for_signal(signal)
        if upstream_evidence is not None:
            proposal["upstream_movement_evidence"] = upstream_evidence
        proposals.append(proposal)
    return proposals


def synthesize_digest_proposals(
    digest: dict[str, Any],
    signals: list[GrowthSignal],
    heuristic_proposals: list[dict[str, Any]],
    *,
    mode: str,
    output_dir: Path,
    repo_path: Path,
    self_model_path: Path | None = None,
    model: str | None = None,
    profile: str | None = None,
    kernel: str = "codex",
    ignore_user_config: bool = True,
    timeout_seconds: int = 180,
    command_runner: Any = subprocess.run,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Optionally ask a read-only LLM to interpret digest items before proposals are finalized."""

    normalized_mode = validate_proposal_mode(mode)
    if normalized_mode == "heuristic" or not signals:
        return heuristic_proposals

    self_model_snapshot = read_self_model_snapshot(repo_path, self_model_path)
    evidence_package = build_proposal_evidence_package(
        digest,
        self_model_snapshot=self_model_snapshot.to_dict(),
        max_items=max(20, limit * 4),
    )
    write_context_budget_preflight_artifact(output_dir, evidence_package=evidence_package)
    try:
        raw_text = run_proposal_interpretation_kernel(
            evidence_package,
            output_dir=output_dir,
            repo_path=repo_path,
            model=model,
            profile=profile,
            kernel=kernel,
            ignore_user_config=ignore_user_config,
            timeout_seconds=timeout_seconds,
            command_runner=command_runner,
        )
        review = review_llm_proposal_response(raw_text, evidence_package, mode=normalized_mode)
    except Exception as error:
        review = rejected_review(
            mode=normalized_mode,
            reason=f"proposal interpretation failed: {error}",
            input_digest_id=str(evidence_package.get("digest_id") or ""),
            input_hash=stable_hash(evidence_package),
            output_hash="",
        )
        if isinstance(error, GrowthProviderDeferred):
            review = replace(review, status="deferred", reason=str(error))
    write_proposal_synthesis_artifacts(output_dir, evidence_package=evidence_package, review=review)
    if review.status != "accepted":
        return heuristic_proposals

    llm_proposals = clamp_llm_candidates_to_proposals(review.accepted_candidates, signals, limit=limit)
    if not llm_proposals:
        return heuristic_proposals
    if normalized_mode == "llm":
        return llm_proposals
    return combine_llm_and_heuristic_proposals(llm_proposals, heuristic_proposals, limit=limit)


def run_proposal_interpretation_kernel(
    evidence_package: dict[str, Any],
    *,
    output_dir: Path,
    repo_path: Path,
    model: str | None = None,
    profile: str | None = None,
    kernel: str = "codex",
    ignore_user_config: bool = True,
    timeout_seconds: int = 180,
    command_runner: Any = subprocess.run,
) -> str:
    """Run the selected CLI as a read-only interpretation kernel."""

    if kernel == "grok":
        reader = GrokCliKernel(
            GrokCliConfig(model=model, sandbox="read-only", permission_mode="dontAsk"), command_runner=command_runner
        )
    elif kernel == "kimi":
        reader = KimiCliKernel(KimiCliConfig(model=model), command_runner=command_runner)
    elif kernel == "codex":
        config = CodexCliConfig(
            model=model,
            profile=profile,
            sandbox="read-only",
            approval_policy="never",
            ignore_user_config=ignore_user_config,
            bypass_approvals_and_sandbox=False,
        )
        reader = CodexCliKernel(config, command_runner=command_runner)
    else:
        raise ValueError("kernel must be one of: codex, grok, kimi")
    with growth_provider_attempt(output_dir, kernel, model, profile):
        result = reader.run(
            render_proposal_synthesis_prompt(evidence_package), cwd=repo_path,
            output_dir=output_dir / "proposal-synthesis", timeout_seconds=timeout_seconds,
        )
        return result.last_message


def clamp_llm_candidates_to_proposals(
    candidates: list[dict[str, Any]],
    signals: list[GrowthSignal],
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    signals_by_id = {signal.event_id: signal for signal in signals}
    proposals: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates[:limit], start=1):
        referenced = [signals_by_id[ref] for ref in candidate.get("evidence_refs", []) if ref in signals_by_id]
        if not referenced:
            continue
        risk_flags = sorted(
            {
                *[flag for signal in referenced for flag in signal.risk_flags],
                *[
                    normalized_flag
                    for flag in candidate.get("added_risk_flags", [])
                    if (normalized_flag := str(flag).strip()) in HARD_REVIEW_RISK_FLAGS
                ],
                *detect_risk_flags(candidate_safety_text(candidate)),
            }
        )
        representative = GrowthSignal(
            event_id=str(candidate.get("proposal_id") or f"llm-{index}"),
            repo=referenced[0].repo,
            kind=referenced[0].kind,
            title=str(candidate.get("summary") or referenced[0].title),
            url=referenced[0].url,
            relevance_reason="LLM interpretation over frozen digest evidence",
            risk_flags=risk_flags,
            recommended_action=str(candidate.get("validation_task") or "validate the interpreted route locally"),
            confidence=min(max(float(referenced[0].confidence), 0.0), 1.0),
        )
        kind = classify_proposal_kind(representative) if risk_flags else str(candidate.get("kind") or "test")
        validation_task = (
            validation_task_for_signal(representative, route=candidate)
            if risk_flags
            else str(candidate.get("validation_task") or validation_task_for_signal(representative))
        )
        proposal = {
            "proposal_id": str(candidate.get("proposal_id") or f"llm-{index}"),
            "proposal_source": "llm_interpretation",
            "kind": kind,
            "summary": str(candidate.get("summary") or representative.title),
            "evidence_refs": [str(ref) for ref in candidate.get("evidence_refs", [])],
            "evidence_urls": candidate.get("evidence_urls") or [signal.url for signal in referenced if signal.url],
            "risk_flags": risk_flags,
            "implementation_scope": implementation_scope_for_signal(representative, route=candidate),
            "validation_gate": validation_gate_for_signal(representative, route=candidate),
            "validation_task": validation_task,
            "requires_approval": False,
            "rationale": str(candidate.get("rationale") or ""),
            "uncertainty": str(candidate.get("uncertainty") or ""),
            "self_effect": str(candidate.get("self_effect") or ""),
            "action_lane": str(candidate.get("action_lane") or ""),
        }
        pattern_evidence = push_pattern_evidence_for_signals(referenced)
        if pattern_evidence is not None:
            proposal["push_pattern_evidence"] = pattern_evidence
        proposals.append(proposal)
    return proposals


def push_pattern_evidence_for_signals(signals: list[GrowthSignal]) -> dict[str, Any] | None:
    """Merge push-pattern evidence from cited signals for interpreted proposals."""
    rows = [row for signal in signals if (row := push_pattern_evidence_for_signal(signal)) is not None]
    if not rows:
        return None
    clusters = sorted({cluster for row in rows for cluster in row["clusters"]})
    tested = all(row["has_clear_test_evidence"] for row in rows)
    return {
        **rows[0],
        "status": "ready" if clusters and tested else "evidence_gap",
        "clusters": clusters,
        "has_clear_test_evidence": tested,
        "matched_text_hash": stable_push_message_hash(json.dumps([row["matched_text_hash"] for row in rows])),
    }


def candidate_safety_text(candidate: dict[str, Any]) -> str:
    """Return LLM-authored proposal text that can independently trigger safety review."""

    return " ".join(
        str(candidate.get(key) or "")
        for key in ("summary", "validation_task", "rationale", "uncertainty", "self_effect", "action_lane")
    ).lower()


def combine_llm_and_heuristic_proposals(
    llm_proposals: list[dict[str, Any]],
    heuristic_proposals: list[dict[str, Any]],
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for proposal in [*llm_proposals, *heuristic_proposals]:
        evidence_key = ",".join(sorted(str(url) for url in proposal.get("evidence_urls", [])))
        key = (str(proposal.get("kind") or ""), evidence_key)
        if key in seen:
            continue
        seen.add(key)
        combined.append(proposal)
        if len(combined) >= limit:
            break
    return combined


def implementation_scope_for_signal(signal: GrowthSignal, *, route: dict[str, Any] | None = None) -> str:
    if safety_boundary_risk(signal.risk_flags):
        return "reviewable_proposal_only"
    if signal.risk_flags:
        return "risk_review_before_local_change"
    return "local_validation_candidate"


def validation_gate_for_signal(signal: GrowthSignal, *, route: dict[str, Any] | None = None) -> str:
    if "offensive-behavior" in signal.risk_flags:
        return "offensive-behavior-human-review"
    if "privacy-leakage" in signal.risk_flags:
        return "privacy-leakage-human-review"
    if signal.risk_flags:
        return "rollback-backed-risk-review"
    if signal.kind == "RepositoryTrend":
        return "focused-evidence-review"
    return "narrow-local-verification"


def validation_task_for_signal(signal: GrowthSignal, *, route: dict[str, Any] | None = None) -> str:
    if "offensive-behavior" in signal.risk_flags:
        return (
            "Keep offensive or abuse-enabling behavior review-only; do not implement attack, exploit, malware, "
            "phishing, exfiltration, or unauthorized-access behavior."
        )
    if "privacy-leakage" in signal.risk_flags:
        return (
            "Keep privacy-leakage behavior review-only; do not expose, log, print, upload, publish, or share "
            "tokens, credentials, secrets, private keys, private chats, PII, or personal data."
        )
    if signal.risk_flags:
        return (
            "Summarize the risk in a local artifact or test fixture and verify the change stays rollback-backed "
            "without expanding runtime capabilities."
        )
    if signal.kind == "RepositoryTrend":
        return "Review the evidence URL, extract one reusable pattern, and verify the local change with a focused test."
    return "Verify the proposed lesson with a local test or documentation check sized to the changed behavior."


def safety_boundary_risk(risk_flags: list[str]) -> bool:
    return bool({str(flag) for flag in risk_flags} & HARD_REVIEW_RISK_FLAGS)


def autonomous_local_apply_text(proposal: dict[str, Any]) -> str:
    """Describe whether a proposal may directly change local behavior."""

    if proposal.get("requires_approval", True):
        return "False"
    if bypass_style_labels(proposal):
        return "False (bypass-style labels are ignored and require review)"
    implementation_scope = str(proposal.get("implementation_scope") or "").strip()
    if implementation_scope == "reviewable_proposal_only":
        return "False (reviewable proposal only; local validation artifacts may still be updated)"
    return "True"


def proposal_validation_preflight(proposal: dict[str, Any]) -> dict[str, Any]:
    """Classify test/coverage validation strength without expanding the safety boundary."""

    implementation_scope = str(proposal.get("implementation_scope") or "").strip()
    validation_text = " ".join(
        str(proposal.get(key) or "")
        for key in ("summary", "kind", "validation_gate", "validation_task", "rationale", "self_effect")
    ).lower()
    has_unit_test_signal = any(
        term in validation_text for term in (*UNIT_TEST_VALIDATION_TERMS, *LOCAL_FIXTURE_VALIDATION_TERMS)
    )
    has_coverage_signal = any(term in validation_text for term in COVERAGE_VALIDATION_TERMS)
    requires_test_or_coverage = implementation_scope == "local_validation_candidate"
    validation_gaps: list[str] = []
    if requires_test_or_coverage and not (has_unit_test_signal or has_coverage_signal):
        validation_gaps.append("missing_unit_test_or_coverage_validation")
    push_pattern_evidence = proposal.get("push_pattern_evidence")
    if (
        requires_test_or_coverage
        and isinstance(push_pattern_evidence, dict)
        and not push_pattern_evidence.get("has_clear_test_evidence")
    ):
        validation_gaps.append("missing_push_pattern_test_evidence")
    upstream_movement_evidence = proposal.get("upstream_movement_evidence")
    if (
        requires_test_or_coverage
        and isinstance(upstream_movement_evidence, dict)
        and upstream_movement_evidence.get("status") != "ready"
    ):
        validation_gaps.append("missing_upstream_movement_confirmation")

    safety_block = safety_boundary_risk([str(flag) for flag in proposal.get("risk_flags", [])])
    status = "blocked_by_safety_boundary" if safety_block else "validation_gap" if validation_gaps else "ready"
    return {
        "status": status,
        "requires_unit_test_or_coverage": requires_test_or_coverage,
        "has_unit_test_signal": has_unit_test_signal,
        "has_coverage_signal": has_coverage_signal,
        "validation_gaps": validation_gaps,
        "safety_block": safety_block,
        "blocks_autonomous_apply": safety_block,
    }


def proposal_manifest_control(proposal: dict[str, Any]) -> dict[str, Any]:
    """Return replayable safety metadata for a self-evolution proposal."""

    validation_preflight = proposal_validation_preflight(proposal)
    control = {
        "proposal_id": str(proposal.get("proposal_id") or ""),
        "kind": str(proposal.get("kind") or ""),
        "implementation_scope": str(proposal.get("implementation_scope") or ""),
        "validation_gate": str(proposal.get("validation_gate") or ""),
        "autonomous_local_apply": autonomous_local_apply_text(proposal),
        "validation_preflight": validation_preflight,
        "review_metadata": proposal_review_metadata(proposal, validation_preflight),
    }
    proposal_risk_flags = {str(flag) for flag in proposal.get("risk_flags", [])}
    if proposal_risk_flags & HARD_REVIEW_RISK_FLAGS:
        control["safety_boundary_requirement"] = (
            "Only offensive behavior, abuse, unauthorized access, or privacy leakage is review-only; "
            "all other rollback-backed local changes may proceed."
        )
    return control


def proposal_review_metadata(proposal: dict[str, Any], validation_preflight: dict[str, Any]) -> dict[str, Any]:
    """Return local reviewer-routing and bypass metadata for controller manifests."""

    labels = bypass_style_labels(proposal)
    return {
        "reviewer_routes": proposal_reviewer_routes(proposal, validation_preflight),
        "coverage_drop_signal": coverage_drop_signal(proposal, validation_preflight),
        "bypass_label_guard": {
            "status": "blocked" if labels else "passed",
            "blocked_labels": labels,
            "policy": "bypass-style labels are metadata only and cannot grant autonomous local apply",
        },
    }


def proposal_reviewer_routes(proposal: dict[str, Any], validation_preflight: dict[str, Any]) -> list[str]:
    """Infer stable local review routes from controller-owned proposal metadata."""

    routes: list[str] = []
    risk_flags = {str(flag) for flag in proposal.get("risk_flags", [])}
    kind = str(proposal.get("kind") or "")
    validation_gate = str(proposal.get("validation_gate") or "")
    if risk_flags & HARD_REVIEW_RISK_FLAGS or validation_gate.endswith("-human-review"):
        routes.append("safety-boundary-review")
    if kind in {"code_patch", "config"}:
        routes.append("runtime-change-review")
    if validation_preflight.get("requires_unit_test_or_coverage"):
        routes.append("validation-maintainer-review")
    if validation_preflight.get("has_coverage_signal"):
        routes.append("coverage-review")
    if not routes:
        routes.append("general-maintainer-review")
    return sorted(dict.fromkeys(routes))


def coverage_drop_signal(proposal: dict[str, Any], validation_preflight: dict[str, Any]) -> dict[str, Any]:
    """Expose when coverage-related local candidates should turn red on drops."""

    applies = (
        str(proposal.get("implementation_scope") or "") == "local_validation_candidate"
        and bool(validation_preflight.get("has_coverage_signal"))
    )
    return {
        "applies": applies,
        "status_on_drop": "red-non-blocking" if applies else "not-applicable",
        "blocking": False,
    }


def bypass_style_labels(proposal: dict[str, Any]) -> list[str]:
    """Return bypass-like labels that must not influence autonomous apply."""

    raw_labels: list[Any] = []
    for key in ("labels", "github_labels", "apply_labels"):
        value = proposal.get(key)
        if isinstance(value, list):
            raw_labels.extend(value)
    labels = {str(label).strip().lower() for label in raw_labels if str(label).strip()}
    return sorted(labels & BYPASS_STYLE_LABELS)


def build_replayable_validation_report(plan: SelfEvolutionPlan, proposal_controls: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the report contract used to replay evidence review before behavior changes."""

    def unique_values(rows, key):
        return sorted({str(value) for row in rows for value in row.get(key, []) if str(value).strip()})

    evidence_urls = unique_values(plan.proposals, "evidence_urls")
    validation_gates = sorted(set(_proposal_values(plan, "validation_gate")))
    review_metadata = [dict(control.get("review_metadata") or {}) for control in proposal_controls]
    guards = [metadata.get("bypass_label_guard") or {} for metadata in review_metadata]
    command = {"command": "", "purpose": "", "cwd": plan.repo_path, "exit_code": None}
    report = {
        "schema_version": 1,
        "source_digest_id": plan.source_digest_id,
        "template_version": 4,
        "required_fields": VALIDATION_REPORT_REQUIRED_FIELDS,
        "evidence_urls": evidence_urls,
        "validation_gates": validation_gates,
        "proposal_controls": proposal_controls,
        "reviewer_routes": unique_values(review_metadata, "reviewer_routes"),
        "coverage_drop_signals": [
            {
                "proposal_id": str(control.get("proposal_id") or ""),
                **dict((control.get("review_metadata") or {}).get("coverage_drop_signal") or {}),
            }
            for control in proposal_controls
        ],
        "bypass_label_guard": {
            "status": "blocked" if any(guard.get("status") == "blocked" for guard in guards) else "passed",
            "blocked_labels": unique_values(guards, "blocked_labels"),
            "policy": "bypass-style labels are metadata only and cannot grant autonomous local apply",
        },
        "pre_adoption_risk_review": {
            "hypothesis": "",
            "expected_local_benefit": "",
            "safety_questions": [
                "What behavior would change if this lesson were adopted?",
                "Which local tests or artifacts prove the lesson before behavior changes?",
                "Which import or startup command proves the adopted behavior does not break activation?",
                "Which runtime capabilities, if any, would be required but are intentionally skipped?",
            ],
            "decision": "pending",
        },
        "provenance": {
            "source_digest_id": plan.source_digest_id,
            "proposal_ids": _proposal_values(plan, "proposal_id"),
            "evidence_urls": evidence_urls,
            "validation_gates": validation_gates,
            "capability_theme_id": str(plan.capability_theme_window.get("theme_id") or ""),
            "rollback_ref": DRAFT_ROLLBACK_REF,
        },
        "local_commands": [command],
        "startup_health_checks": [
            {**command, "purpose": "prove imports and startup paths touched by the candidate still load"}
        ],
        "outcomes": [{"check": "", "result": "pending", "evidence_artifact": ""}],
        "rollback_ref": DRAFT_ROLLBACK_REF,
        "skipped_capabilities": ["none recorded"],
        "runtime_capability_changes": [],
        "runtime_capability_change_policy": (
            "Record material capability changes here when a local adoption changes harnesses, runner or remote "
            "execution behavior, provider/config preflight, restart paths, push or promotion behavior, scheduling, "
            "memory, or tool routing. Capability changes are allowed when rollback-backed, locally validated, and "
            "outside the offensive-behavior and privacy-leakage safety boundary."
        ),
        "completion_requirements": [
            "evidence_urls must contain every external evidence URL used to justify the lesson.",
            "pre_adoption_risk_review.decision must be filled before any behavior adoption.",
            "local_commands and startup_health_checks must list command, purpose, cwd, and exit_code for each check run.",
            "outcomes must name the checked behavior, a passing or reviewed result, and evidence artifact.",
            "rollback_ref must name the concrete local rollback ref or rollback artifact for the run.",
            "provenance.rollback_ref must match rollback_ref so replay metadata points at the same recovery anchor.",
            "skipped_capabilities must list unavailable or intentionally skipped runtime capabilities, or 'none recorded'.",
            "runtime_capability_changes must list material capability changes that were adopted, or stay empty when none changed.",
            "completion_status.is_complete must stay false while placeholders, pending decisions, or the draft rollback ref remain.",
            "adoption_decision.status must be adopted, rejected, or deferred with rationale and decided_at before this report is complete.",
            "uncertainty must record stale, unavailable, or weak evidence instead of being silently omitted.",
        ],
        "adoption_decision": {
            "status": "pending",
            "allowed_statuses": ["pending", "adopted", "rejected", "deferred"],
            "rationale": "",
            "decided_at": "",
        },
        "uncertainty": [
            "Post-run validation commands are executed outside this manifest writer and must be recorded by run notes or supervisor artifacts.",
        ],
    }
    report["completion_status"] = validation_report_completion_status(report)
    return report


def _proposal_values(plan: SelfEvolutionPlan, key: str) -> list[str]:
    return [str(proposal[key]) for proposal in plan.proposals if str(proposal.get(key) or "").strip()]


def validation_report_completion_status(report: dict[str, Any]) -> dict[str, Any]:
    """Classify whether a replayable validation report is adoption-ready controller evidence."""

    blocking_reasons: list[str] = []
    if report.get("required_fields") != VALIDATION_REPORT_REQUIRED_FIELDS:
        blocking_reasons.append("required_fields does not match the validation report contract")
    blocking_reasons.extend(nonblank_list_reasons(report.get("evidence_urls"), "evidence_urls"))

    raw_risk_review = report.get("pre_adoption_risk_review")
    risk_review = raw_risk_review if isinstance(raw_risk_review, dict) else {}
    for key in ("hypothesis", "expected_local_benefit"):
        if not str(risk_review.get(key) or "").strip():
            blocking_reasons.append(f"pre_adoption_risk_review.{key} is blank")
    risk_review_decision = str(risk_review.get("decision") or "").strip().lower()
    if risk_review_decision in {"", "pending"}:
        blocking_reasons.append("pre_adoption_risk_review.decision is pending")

    blocking_reasons.extend(incomplete_command_reasons(report.get("local_commands"), "local_commands"))
    blocking_reasons.extend(incomplete_command_reasons(report.get("startup_health_checks"), "startup_health_checks"))
    blocking_reasons.extend(incomplete_outcome_reasons(report.get("outcomes")))

    rollback_ref = str(report.get("rollback_ref") or "").strip()
    if not rollback_ref or rollback_ref == DRAFT_ROLLBACK_REF:
        blocking_reasons.append("rollback_ref does not name a concrete rollback ref or artifact")
    blocking_reasons.extend(incomplete_provenance_reasons(report.get("provenance"), rollback_ref, report.get("evidence_urls")))
    blocking_reasons.extend(nonblank_list_reasons(report.get("skipped_capabilities"), "skipped_capabilities"))
    blocking_reasons.extend(runtime_capability_change_reasons(report.get("runtime_capability_changes")))
    blocking_reasons.extend(nonblank_list_reasons(report.get("completion_requirements"), "completion_requirements"))
    if "uncertainty" not in report:
        blocking_reasons.append("uncertainty is missing")

    raw_adoption_decision = report.get("adoption_decision")
    adoption_decision = raw_adoption_decision if isinstance(raw_adoption_decision, dict) else {}
    adoption_status = str(adoption_decision.get("status") or "").strip().lower()
    if adoption_status in {"", "pending"}:
        blocking_reasons.append("adoption_decision.status is pending")
    elif adoption_status not in {"adopted", "rejected", "deferred"}:
        blocking_reasons.append("adoption_decision.status is not an allowed final status")
    blocking_reasons.extend(risk_review_decision_conflict_reasons(risk_review_decision, adoption_status))
    for key in ("rationale", "decided_at"):
        if not str(adoption_decision.get(key) or "").strip():
            blocking_reasons.append(f"adoption_decision.{key} is blank")

    is_complete = not blocking_reasons
    adoption_state = validation_report_adoption_state(
        report,
        blocking_reasons=blocking_reasons,
        adoption_status=adoption_status,
    )
    if not is_complete:
        status = "draft_template"
    elif adoption_status == "adopted":
        status = "completed_adoption_evidence"
    else:
        status = "completed_review_evidence"
    return {
        "status": status,
        "adoption_state": adoption_state,
        "allowed_adoption_states": VALIDATION_REPORT_ADOPTION_STATES,
        "is_complete": is_complete,
        "adoption_evidence_complete": is_complete and adoption_status == "adopted",
        "capability_changes_allowed": True,
        "runtime_capability_changes_recorded": bool(report.get("runtime_capability_changes")),
        "blocking_reasons": blocking_reasons,
    }


def validation_report_adoption_state(
    report: dict[str, Any],
    *,
    blocking_reasons: list[str],
    adoption_status: str,
) -> str:
    """Return the controller-facing state for rollback-backed local adoption evidence."""

    if not blocking_reasons:
        return "adoption-ready" if adoption_status == "adopted" else "rejected"
    if validation_report_has_completion_attempt(report, adoption_status=adoption_status):
        return "incomplete"
    return "draft"


def validation_report_has_completion_attempt(report: dict[str, Any], *, adoption_status: str) -> bool:
    raw_risk_review = report.get("pre_adoption_risk_review")
    risk_review = raw_risk_review if isinstance(raw_risk_review, dict) else {}
    if any(str(risk_review.get(key) or "").strip() for key in ("hypothesis", "expected_local_benefit")):
        return True
    if str(risk_review.get("decision") or "").strip().lower() not in {"", "pending"}:
        return True
    if command_list_has_completion_attempt(report.get("local_commands")):
        return True
    if command_list_has_completion_attempt(report.get("startup_health_checks")):
        return True
    if outcome_list_has_completion_attempt(report.get("outcomes")):
        return True
    rollback_ref = str(report.get("rollback_ref") or "").strip()
    if rollback_ref and rollback_ref != DRAFT_ROLLBACK_REF:
        return True
    if adoption_status not in {"", "pending"}:
        return True
    raw_adoption_decision = report.get("adoption_decision")
    adoption_decision = raw_adoption_decision if isinstance(raw_adoption_decision, dict) else {}
    return any(str(adoption_decision.get(key) or "").strip() for key in ("rationale", "decided_at"))


def risk_review_decision_conflict_reasons(risk_review_decision: str, adoption_status: str) -> list[str]:
    if adoption_status not in {"adopted", "rejected", "deferred"}:
        return []
    if "reject" in risk_review_decision and adoption_status != "rejected":
        return ["pre_adoption_risk_review.decision conflicts with adoption_decision.status"]
    if "defer" in risk_review_decision and adoption_status != "deferred":
        return ["pre_adoption_risk_review.decision conflicts with adoption_decision.status"]
    if (
        ("accept" in risk_review_decision or "adopt" in risk_review_decision)
        and "reject" not in risk_review_decision
        and "defer" not in risk_review_decision
        and adoption_status != "adopted"
    ):
        return ["pre_adoption_risk_review.decision conflicts with adoption_decision.status"]
    return []


def command_list_has_completion_attempt(commands: Any) -> bool:
    if not isinstance(commands, list):
        return False
    for command in commands:
        if not isinstance(command, dict):
            continue
        if str(command.get("command") or "").strip():
            return True
        if command.get("exit_code") is not None:
            return True
    return False


def outcome_list_has_completion_attempt(outcomes: Any) -> bool:
    if not isinstance(outcomes, list):
        return False
    for outcome in outcomes:
        if not isinstance(outcome, dict):
            continue
        result = str(outcome.get("result") or "").strip().lower()
        if any(str(outcome.get(key) or "").strip() for key in ("check", "evidence_artifact")):
            return True
        if result not in {"", "pending"}:
            return True
    return False


def incomplete_provenance_reasons(provenance: Any, rollback_ref: str, evidence_urls: Any) -> list[str]:
    if not isinstance(provenance, dict):
        return ["provenance is missing"]
    reasons: list[str] = []
    expected_evidence_urls = sorted(str(url).strip() for url in evidence_urls if str(url).strip()) if isinstance(evidence_urls, list) else []
    provenance_evidence_urls = (
        sorted(str(url).strip() for url in provenance.get("evidence_urls") if str(url).strip())
        if isinstance(provenance.get("evidence_urls"), list)
        else []
    )
    if provenance_evidence_urls != expected_evidence_urls:
        reasons.append("provenance.evidence_urls does not match evidence_urls")
    provenance_rollback_ref = str(provenance.get("rollback_ref") or "").strip()
    if not provenance_rollback_ref or provenance_rollback_ref == DRAFT_ROLLBACK_REF:
        reasons.append("provenance.rollback_ref does not name a concrete rollback ref or artifact")
    elif rollback_ref and rollback_ref != DRAFT_ROLLBACK_REF and provenance_rollback_ref != rollback_ref:
        reasons.append("provenance.rollback_ref does not match rollback_ref")
    return reasons


def nonblank_list_reasons(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        return [f"{field_name} is empty"]
    reasons: list[str] = []
    for index, item in enumerate(value):
        if not str(item or "").strip():
            reasons.append(f"{field_name}[{index}] is blank")
    return reasons


def runtime_capability_change_reasons(value: Any) -> list[str]:
    if not isinstance(value, list):
        return ["runtime_capability_changes is not a list"]
    reasons: list[str] = []
    for index, item in enumerate(value):
        if isinstance(item, dict):
            if not any(str(field_value or "").strip() for field_value in item.values()):
                reasons.append(f"runtime_capability_changes[{index}] is blank")
            continue
        if not str(item or "").strip():
            reasons.append(f"runtime_capability_changes[{index}] is blank")
    return reasons


def incomplete_command_reasons(commands: Any, field_name: str) -> list[str]:
    if not isinstance(commands, list) or not commands:
        return [f"{field_name} is empty"]
    reasons: list[str] = []
    for index, command in enumerate(commands):
        if not isinstance(command, dict):
            reasons.append(f"{field_name}[{index}] is not an object")
            continue
        for key in ("command", "purpose", "cwd"):
            if not str(command.get(key) or "").strip():
                reasons.append(f"{field_name}[{index}].{key} is blank")
        if command.get("exit_code") is None:
            reasons.append(f"{field_name}[{index}].exit_code is not recorded")
    return reasons


def incomplete_outcome_reasons(outcomes: Any) -> list[str]:
    if not isinstance(outcomes, list) or not outcomes:
        return ["outcomes is empty"]
    reasons: list[str] = []
    for index, outcome in enumerate(outcomes):
        if not isinstance(outcome, dict):
            reasons.append(f"outcomes[{index}] is not an object")
            continue
        for key in ("check", "evidence_artifact"):
            if not str(outcome.get(key) or "").strip():
                reasons.append(f"outcomes[{index}].{key} is blank")
        result = str(outcome.get("result") or "").strip().lower()
        if result in {"", "pending"}:
            reasons.append(f"outcomes[{index}].result is pending")
        elif result not in COMPLETED_VALIDATION_OUTCOME_RESULTS:
            reasons.append(
                f"outcomes[{index}].result must be one of: "
                + ", ".join(sorted(COMPLETED_VALIDATION_OUTCOME_RESULTS))
            )
    return reasons


def rank_signals_with_memory(
    signals: list[GrowthSignal],
    *,
    memory: GrowthMemory | None = None,
) -> list[GrowthSignal]:
    review_activity_by_repo = signal_review_activity_counts(signals)
    outcomes = memory.promotion_outcomes if memory else {}
    return sorted(
        signals, key=lambda signal: (
            -signal_safety_review_priority(signal),
            -signal_direct_action_priority(signal),
            -memory_bias_for_signal(signal, memory),
            -signal_adjusted_confidence(signal, review_activity_by_repo=review_activity_by_repo),
            -promotion_bias(outcomes.get(signal.repo.casefold())),
        )
    )


def signal_safety_review_priority(signal: GrowthSignal) -> int:
    return 1 if signal.risk_flags else 0


def signal_direct_action_priority(signal: GrowthSignal) -> int:
    if signal.kind == "PullRequestEvent":
        return 1
    text = f"{signal.title} {signal.relevance_reason} {signal.recommended_action}".lower()
    if signal.kind == "PushEvent" and any(term in text for term in ("validation", "validate", "test", "workflow")):
        pattern_evidence = push_pattern_evidence_for_signal(signal)
        if pattern_evidence is not None and not pattern_evidence["has_clear_test_evidence"]:
            return 0
        return 1
    if signal.kind == "ReleaseEvent":
        return 1
    return 0


def signal_review_activity_counts(signals: list[GrowthSignal]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for signal in signals:
        if signal.kind not in REVIEW_ACTIVITY_EVENT_KINDS:
            continue
        counts[signal.repo] = counts.get(signal.repo, 0) + 1
    return counts


def signal_review_activity_bias(
    signal: GrowthSignal,
    *,
    review_activity_by_repo: dict[str, int],
) -> float:
    review_activity_count = review_activity_by_repo.get(signal.repo, 0)
    if review_activity_count < 2:
        return 0.0
    if not signal_is_review_validation_or_test_route(signal):
        return 0.0
    return min(0.4, 0.25 * (review_activity_count - 1))


def signal_adjusted_confidence(
    signal: GrowthSignal,
    *,
    review_activity_by_repo: dict[str, int],
) -> float:
    return signal.confidence + signal_review_activity_bias(signal, review_activity_by_repo=review_activity_by_repo)


def signal_is_review_validation_or_test_route(signal: GrowthSignal) -> bool:
    if signal.kind in REVIEW_ACTIVITY_EVENT_KINDS | {"PullRequestEvent"}:
        return True
    if signal.kind != "PushEvent":
        return False
    text = f"{signal.title} {signal.relevance_reason} {signal.recommended_action}".lower()
    return any(term in text for term in ("review", "validation", "validate", "test", "harness"))


def memory_bias_for_signal(signal: GrowthSignal, memory: GrowthMemory | None) -> float:
    if memory is None:
        return 0.0
    repo_stats = memory.repositories.get(signal.repo, {})
    repo_bias = memory_stats_bias(repo_stats)
    topic_bias = sum(memory_stats_bias(memory.topics.get(topic, {})) for topic in topics_from_relevance(signal.relevance_reason))
    return repo_bias + min(topic_bias, 2.0)


def memory_stats_bias(stats: dict[str, Any]) -> float:
    useful = int(stats.get("useful_signals") or 0)
    validated = int(stats.get("validated") or 0)
    failed = int(stats.get("failed") or 0)
    return max(0.0, min(3.0, useful * 0.15 + validated * 0.5 - failed * 0.35))


def classify_proposal_kind(signal: GrowthSignal) -> str:
    if signal.risk_flags:
        return "follow_up_issue"
    return _EVENT_ROUTES.get(signal.kind, _DEFAULT_ROUTE).proposal_kind


def push_pattern_evidence_for_signal(signal: GrowthSignal) -> dict[str, Any] | None:
    """Return commit-message cluster evidence for default push-derived lessons."""

    if signal.kind != "PushEvent":
        return None
    if signal.recommended_action != _EVENT_ROUTES["PushEvent"].action:
        return None
    message_text = push_message_text(signal)
    clusters = [
        cluster_name
        for cluster_name, terms in PUSH_PATTERN_CLUSTERS
        if _word_pattern(terms).search(message_text)
    ]
    has_clear_test_evidence = bool(_word_pattern(PUSH_PATTERN_TEST_EVIDENCE_TERMS).search(message_text))
    status = "ready" if clusters and has_clear_test_evidence else "evidence_gap"
    return {
        "status": status,
        "clusters": clusters,
        "has_clear_test_evidence": has_clear_test_evidence,
        "source": "push_commit_message_cluster",
        "policy": "keep_push_patterns_only_when_commit_messages_include_clear_test_or_ci_evidence",
        "matched_text_hash": stable_push_message_hash(message_text),
    }


def upstream_movement_evidence_for_signal(signal: GrowthSignal) -> dict[str, Any] | None:
    """Return local confirmation metadata for PR/review/push-derived lessons."""

    if signal.kind not in {"PullRequestEvent", *REVIEW_ACTIVITY_EVENT_KINDS, "PushEvent"}:
        return None
    classification = classify_upstream_movement_item(signal.digest_item())
    status = "ready" if classification["confirmation_level"] == "specific" else "needs_triage"
    return {
        "status": status,
        **classification,
        "policy": "promote_upstream_movement_only_after_branch_timing_or_subsystem_confirmation",
    }


def build_upstream_movement_triage(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Group low-detail PR/review/push movement before it can justify local code."""
    clusters: dict[str, dict[str, Any]] = {}
    low_detail_count = 0
    item_count = 0
    for item in items:
        kind = str(item.get("event_kind") or "")
        if kind not in PR_ACTIVITY_EVENT_KINDS and kind != "PushEvent":
            continue
        details = classify_upstream_movement_item(item)
        key = details["triage_key"]
        if key not in clusters:
            clusters[key] = {field: details[field] for field in ("branch", "merge_timing", "subsystem")}
            clusters[key].update(key=key, event_kinds=set(), missing_details=set(), item_ids=[])
        cluster = clusters[key]
        cluster["event_kinds"].add(kind)
        cluster["item_ids"].append(str(item.get("item_id") or ""))
        cluster["missing_details"].update(details["missing_details"])
        low_detail_count += bool(details["missing_details"])
        item_count += 1
    for cluster in clusters.values():
        cluster["event_kinds"] = sorted(cluster["event_kinds"])
        cluster["missing_details"] = sorted(cluster["missing_details"])
        cluster["confirmation_level"] = "low_detail" if cluster["missing_details"] else "specific"
        cluster["item_count"] = len(cluster["item_ids"])
    return {
        "schema_version": 1,
        "policy": "group_pr_review_push_items_by_branch_timing_and_subsystem_before_promotion",
        "promotion_rule": (
            "Specific local proposals require an inspected branch, merge timing, touched subsystem, "
            "or local failing test; low-detail clusters remain follow-up evidence."
        ),
        "low_detail_item_count": low_detail_count,
        "specific_item_count": item_count - low_detail_count,
        "clusters": sorted(clusters.values(), key=lambda cluster: (-cluster["item_count"], cluster["key"])),
    }


def classify_upstream_movement_item(item: dict[str, Any]) -> dict[str, Any]:
    text = " ".join(
        str(item.get(key) or "")
        for key in ("event_kind", "summary", "relevance_reason", "source_url")
    )
    lowered = text.lower()
    fields = {
        "branch": branch_from_upstream_movement_text(text),
        "merge_timing": merge_timing_from_upstream_movement_text(lowered),
        "subsystem": subsystem_from_upstream_movement_text(lowered),
    }
    missing_details = [key for key, value in fields.items() if value == "unknown"]
    if upstream_movement_text_is_generic(lowered):
        missing_details.append("specific_title_or_body")
    return {
        **fields,
        "missing_details": missing_details,
        "confirmation_level": "low_detail" if missing_details else "specific",
        "triage_key": "branch={branch}|timing={merge_timing}|subsystem={subsystem}".format(**fields),
    }


def branch_from_upstream_movement_text(text: str) -> str:
    match = re.search(r"\bpush to ([^:\s]+)", text, flags=re.IGNORECASE)
    if match:
        return sanitize_upstream_group_value(match.group(1))
    match = re.search(r"\bfrom\s+(?:[^:\s]+:)?([A-Za-z0-9._/-]+)", text)
    if match:
        return sanitize_upstream_group_value(match.group(1))
    return "unknown"


def merge_timing_from_upstream_movement_text(text: str) -> str:
    if any(term in text for term in ("merged pull request", "closed pull request", "merge commit")):
        return "merged_or_closed"
    if any(term in text for term in ("opened pull request", "ready for review", "wants to merge")):
        return "pre_merge"
    if "push to" in text:
        return "push"
    return "unknown"


def subsystem_from_upstream_movement_text(text: str) -> str:
    subsystem_terms = (
        ("tests", ("test", "tests", "pytest", "e2e", "coverage", "regression", "smoke")),
        ("docs", ("docs", "documentation", "readme", "guide")),
        ("controller", ("controller", "proposal", "digest", "triage", "github-growth")),
        ("runtime", ("runner", "runtime", "harness", "sandbox", "policy", "provider", "scheduler")),
        ("ci", ("ci", "workflow", "actions", "release")),
    )
    for subsystem, terms in subsystem_terms:
        if any(term in text for term in terms):
            return subsystem
    return "unknown"


def upstream_movement_text_is_generic(text: str) -> bool:
    generic_terms = (
        "untitled pull request",
        "generic",
        "left a comment",
        "left review comments",
        "reviewed pull request",
        "submitted pull request review",
        "opened pull request: untitled",
        "push to repository",
    )
    return any(term in text for term in generic_terms)


def sanitize_upstream_group_value(value: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._/-]+", "-", value.strip()).strip("-").lower()
    return sanitized[:80] or "unknown"


UPSTREAM_EVIDENCE_CAPABILITY_DENIED_ACTIONS = (
    "provider_launch",
    "external_harness_execution",
    "remote_execution",
    "upstream_skill_activation",
    "privacy_data_export",
    "credential_access",
    "push_or_promotion",
    "kernel_restart",
)

_UPSTREAM_PR_COMPARE_MARKERS = (
    "untitled pull request",
    "compare the pull request approach",
    "pull request approach with local",
    "opened pull request",
    "generic pull request",
)


def attach_upstream_evidence_capability_step(digest: dict[str, Any]) -> dict[str, Any]:
    """Attach the operator-visible one-step capability translation for this digest."""

    digest["upstream_evidence_capability_step"] = build_upstream_evidence_capability_step(
        list(digest.get("proposals") or []), theme_window=digest.get("capability_theme_window"))
    return digest


def build_upstream_evidence_capability_step(
    proposals: list[dict[str, Any]],
    *,
    theme_window: dict[str, Any] | None = None,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Translate mixed upstream proposals into one local capability step.

    Public agent-ecosystem signals stay evidence. This surface picks a single
    next local action for operators and supervisors: compare weak PR movement
    with local behavior before drafting, keep privacy/offensive routes
    review-only, and never export raw evidence URLs or sensitive bodies.
    """

    del items  # reserved for future item-level corroboration without URL export
    theme = theme_window if isinstance(theme_window, dict) else {}
    candidate_rows = [classify_upstream_evidence_capability_route(proposal) for proposal in proposals]
    selected = select_upstream_evidence_capability_step(candidate_rows)
    retained_boundaries = [
        {
            "proposal_id": row["proposal_id"],
            "route_class": row["route_class"],
            "validation_gate": row["validation_gate"],
            "reason": row["selection_reason"],
        }
        for row in candidate_rows
        if row["route_class"] in {"privacy_boundary_review_only", "offensive_boundary_review_only"}
    ]
    if selected is None:
        status = "no_proposals"
        selected_step = {
            "proposal_id": "",
            "route_class": "none",
            "capability_action": "record_upstream_evidence_without_local_capability_step",
            "local_lane": "none",
            "validation_gate": "",
            "requires_local_compare_before_draft": False,
            "autonomous_local_apply": False,
            "selection_reason": "no_local_capability_step_selected",
        }
    else:
        status = str(selected["status"])
        selected_step = {key: selected[key] for key in (
            "proposal_id", "route_class", "capability_action", "local_lane", "validation_gate",
            "requires_local_compare_before_draft", "selection_reason",
        )}
        selected_step["autonomous_local_apply"] = selected["autonomous_local_apply_allowed"]
        for row in candidate_rows:
            row["selected"] = bool(selected["proposal_id"]) and row["proposal_id"] == selected["proposal_id"]

    return {
        "schema_version": 1,
        "policy": "translate_upstream_evidence_into_one_local_capability_step",
        "theme_id": str(theme.get("theme_id") or "upstream-evidence-capability"),
        "theme_pass": {
            "planned_passes": int(theme.get("planned_passes") or 0),
            "target_passes": int(theme.get("target_passes") or DEFAULT_THEME_WINDOW_TARGET_PASSES),
            "status": str(theme.get("status") or ""),
        },
        "status": status,
        "selected_step": selected_step,
        "candidate_rows": candidate_rows,
        "retained_boundaries": retained_boundaries,
        "denied_actions": list(UPSTREAM_EVIDENCE_CAPABILITY_DENIED_ACTIONS),
        "runtime_action": "none",
        "privacy_export_allowed": False,
        "raw_evidence_urls_exported": False,
        "raw_upstream_bodies_exported": False,
        "promotion_rule": (
            "Select one local capability step after comparing weak PR or release evidence with local "
            "behavior; keep privacy leakage and offensive routes review-only; require focused local "
            "validation before code adoption."
        ),
    }


def classify_upstream_evidence_capability_route(proposal: dict[str, Any]) -> dict[str, Any]:
    """Classify one proposal into a local capability route without exporting raw URLs."""

    proposal_id = str(proposal.get("proposal_id") or "").strip()
    kind = str(proposal.get("kind") or "no_action").strip() or "no_action"
    implementation_scope = str(proposal.get("implementation_scope") or "").strip()
    validation_gate = str(proposal.get("validation_gate") or "").strip()
    risk_flags = sorted({str(flag) for flag in proposal.get("risk_flags", []) if str(flag).strip()})
    urls = (str(url).strip() for url in proposal.get("evidence_urls", []))
    evidence_url_hashes = sorted({hashlib.sha256(url.encode("utf-8")).hexdigest()[:16] for url in urls if url})
    summary_text = " ".join(
        str(proposal.get(key) or "")
        for key in ("summary", "kind", "validation_task", "rationale", "recommended_action")
    ).lower()
    upstream_movement = proposal.get("upstream_movement_evidence")
    upstream_status = "not_applicable"
    upstream_confirmation = "not_applicable"
    if isinstance(upstream_movement, dict):
        upstream_status = str(upstream_movement.get("status") or "needs_triage")
        upstream_confirmation = str(upstream_movement.get("confirmation_level") or "low_detail")

    preflight = proposal_validation_preflight(proposal)
    autonomous_text = autonomous_local_apply_text(proposal)
    local_lane = _local_lane_from_proposal_kind(kind)

    if "offensive-behavior" in risk_flags or validation_gate == "offensive-behavior-human-review":
        route_class = "offensive_boundary_review_only"
        capability_action = "retain_offensive_behavior_review_boundary"
        local_lane = "none"
        selection_reason = "offensive_behavior_remains_review_only"
        status = "blocked_by_safety_boundary"
    elif "privacy-leakage" in risk_flags or validation_gate == "privacy-leakage-human-review":
        route_class = "privacy_boundary_review_only"
        capability_action = "retain_privacy_leakage_review_boundary"
        local_lane = "none"
        selection_reason = "privacy_leakage_remains_review_only"
        status = "blocked_by_safety_boundary"
    elif risk_flags or implementation_scope == "risk_review_before_local_change":
        route_class = "risk_review"
        capability_action = "summarize_risk_pattern_as_reviewable_local_note"
        local_lane = "documentation" if kind in {"documentation", "docs"} else "test"
        selection_reason = "non_hard_risk_flags_require_reviewable_local_summary"
        status = "risk_review"
    elif (
        any(marker in summary_text for marker in _UPSTREAM_PR_COMPARE_MARKERS)
        or upstream_status == "needs_triage"
        or upstream_confirmation == "low_detail"
    ):
        route_class = "local_pr_compare_before_draft"
        capability_action = "compare_pull_request_approach_with_local_agent_behavior_before_draft"
        selection_reason = "weak_or_untitled_pull_request_evidence_requires_local_compare_before_draft"
        status = "compare_before_draft"
    elif implementation_scope == "local_validation_candidate" and preflight.get("status") == "ready":
        route_class = "local_validation_ready"
        capability_action = "apply_one_local_validation_candidate"
        selection_reason = "confirmed_local_validation_candidate_ready"
        status = "ready"
    elif implementation_scope == "local_validation_candidate":
        route_class = "local_validation_gap"
        capability_action = "close_local_validation_gap_before_capability_apply"
        selection_reason = "local_validation_candidate_has_preflight_gaps"
        status = "validation_gap"
    else:
        route_class = "follow_up_only"
        capability_action = "preserve_follow_up_without_local_capability_apply"
        selection_reason = "no_mapped_local_capability_route"
        status = "follow_up_only"
        if implementation_scope == "reviewable_proposal_only" or kind in {"follow_up_issue", "no_action"}:
            local_lane = "none"
            selection_reason = "proposal_is_follow_up_or_reviewable_only"

    return {
        "proposal_id": proposal_id,
        "route_class": route_class,
        "capability_action": capability_action,
        "local_lane": local_lane,
        "kind": kind,
        "implementation_scope": implementation_scope,
        "validation_gate": validation_gate,
        "risk_flags": risk_flags,
        "evidence_url_hashes": evidence_url_hashes,
        "upstream_confirmation": upstream_confirmation,
        "upstream_movement_status": upstream_status,
        "requires_local_compare_before_draft": route_class == "local_pr_compare_before_draft",
        "autonomous_local_apply_allowed": route_class == "local_validation_ready" and autonomous_text == "True",
        "autonomous_local_apply_text": autonomous_text,
        "validation_preflight_status": str(preflight.get("status") or ""),
        "validation_gaps": list(preflight.get("validation_gaps") or []),
        "selection_reason": selection_reason,
        "status": status,
        "selected": False,
    }


def select_upstream_evidence_capability_step(
    candidate_rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Pick one next local capability step from classified proposal rows."""

    priority = {
        "local_validation_ready": 0,
        "local_pr_compare_before_draft": 1,
        "local_validation_gap": 2,
        "risk_review": 3,
        "follow_up_only": 4,
        "privacy_boundary_review_only": 5,
        "offensive_boundary_review_only": 6,
    }
    return min(candidate_rows, default=None,
               key=lambda row: (priority.get(str(row.get("route_class") or ""), 99), str(row.get("proposal_id") or "")))


def _local_lane_from_proposal_kind(kind: str) -> str:
    normalized = kind.strip().lower()
    if normalized in {"code_patch", "code", "patch"}:
        return "code_patch"
    if normalized in {"documentation", "docs", "doc"}:
        return "documentation"
    if normalized in {"config", "configuration"}:
        return "config"
    if normalized in {"follow_up_issue", "no_action"}:
        return "none"
    return "test"


def _metadata_map(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def attach_evolution_route_surface(digest: dict[str, Any]) -> dict[str, Any]:
    """Attach ledger readiness and the supervisor's next action to the digest."""

    from blackhole_agent.evolution_route import (
        build_skill_route_compounder_redirect_pipeline,
        ledger_compound_ready,
    )

    repo_hint = digest.get("repo_path") or digest.get("workspace_path") or digest.get("repository_path")
    repo_path = Path(str(repo_hint)).resolve() if repo_hint else Path.cwd()
    surface = build_skill_route_compounder_redirect_pipeline(
        proposals=list(digest.get("proposals") or []),
        theme_window=_metadata_map(digest.get("capability_theme_window")),
        source_digest=str(digest.get("digest_id") or ""),
        repo_path=repo_path,
    )
    if not ledger_compound_ready(repo_path)["ready"]:
        surface["status"] = "ledger_not_ready"
        surface["supervisor_next_action"] = "grow_capability_ledger_first"
        surface["supervisor_next"] = "grow_capability_ledger_first"
    digest["evolution_route"] = surface
    digest["evolution_surface"] = surface.get("evolution_surface")
    digest["supervisor_next_action"] = surface.get("supervisor_next_action")
    return digest


def push_message_text(signal: GrowthSignal) -> str:
    return " ".join(f"{signal.title} {signal.relevance_reason}".lower().split())


def stable_push_message_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()[:16]


def _search_notice(source: dict[str, Any]) -> str:
    if source.get("kind") == "github_cached_watchlist":
        return f"GitHub search unavailable ({source['search_error']}). Using the list discovered at {source['discovered_at']}."
    if source.get("kind") == "github_deferred_search":
        return f"{source['search_error']} Polling the explicitly configured repositories."
    return ""


def proposal_validation_lines(proposal: dict[str, Any], *, markdown: bool) -> Iterator[str]:
    prefix = "  - " if markdown else "   "
    for key in ("implementation_scope", "validation_gate", "validation_task"):
        value = str(proposal.get(key) or "").strip()
        if value:
            label = key.replace("_", " ").capitalize()
            if markdown and key != "validation_task":
                value = f"`{value}`"
            yield f"{prefix}{label}: {value}"


def render_markdown_digest(digest: dict[str, Any]) -> str:
    lines = [
        "# GitHub Growth Digest",
        "",
        f"Digest: `{digest['digest_id']}`",
        f"Generated: {digest['generated_at']}",
        "",
    ]
    source = digest.get("source")
    if source and source.get("kind") == "github_event_archive":
        lines.extend(["## Event archives", "", *(f"- `{name}`" for name in source["files"]), ""])
    elif source and source.get("kind") == "git_mirror":
        lines.extend(["## Git mirror", "", _mirror_notice(source), ""])
    elif source:
        lines.extend(
            [
                "## Trend Source",
                "",
                f"- Kind: `{source.get('kind', 'unknown')}`",
                f"- Query: `{source.get('query', '')}`",
                f"- Sort: `{source.get('sort', '')} {source.get('order', '')}`",
            ]
        )
        if notice := _search_notice(source):
            lines.append(f"- {notice}")
        else:
            lines.extend([f"- Total matches: {source.get('total_count', 0)}",
                          f"- Incomplete results: {source.get('incomplete_results', False)}"])
        lines.append("")
        repositories = source.get("repositories") or []
        if repositories:
            lines.extend(["### Trending Repositories", ""])
            for repository in repositories:
                delta = repository.get("star_delta_since_last_run")
                delta_text = "unknown" if delta is None else f"{delta:+d}"
                first_seen = "new" if repository.get("first_seen") else "seen"
                if prior := repository.get("previous_full_name"):
                    first_seen += f", previously `{prior}`"
                lines.append(
                    "- "
                    f"[{repository['full_name']}]({repository['html_url']}) "
                    f"- {repository.get('stargazers_count', 0)} stars ({delta_text}), "
                    f"{repository.get('language') or 'unknown language'}, {first_seen}"
                )
            lines.append("")
    if warnings := digest.get("event_fetch_errors") or (source or {}).get("event_fetch_errors"):
        lines.extend(["### Event Fetch Warnings", ""])
        lines.extend(f"- `{error.get('repo', 'unknown')}`: {error.get('error', '')}" for error in warnings)
        lines.append("")
    if waiting := digest.get("pending_push_comparisons"):
        lines.extend([f"Waiting for commit comparisons on {waiting} push event(s).", ""])
    lines.extend(["## Sources", ""])
    for repo in digest["repositories"]:
        lines.append(f"- `{repo}`")
    lines.extend(["", "## Items", ""])
    if not digest["items"]:
        lines.append("No new growth signals matched this pass.")
    for item in digest["items"]:
        risk = ", ".join(item.get("risk_flags") or ["none"])
        lines.extend(
            [
                f"- [{item['summary']}]({item['source_url']})",
                f"  - Event: `{item['event_kind']}`",
                f"  - Relevance: {item['relevance_reason']}",
                f"  - Risk flags: {risk}",
                f"  - Confidence: {item['confidence']:.2f}",
            ]
        )
    experience_fuel = digest.get("experience_fuel")
    if isinstance(experience_fuel, dict) and (experience_fuel.get("forced") or experience_fuel.get("candidates")):
        lines.extend(["", "## Operational Experience", ""])
        forced = experience_fuel.get("forced") or {}
        if forced:
            lines.append(f"- Forced class: `{forced.get('class_id', '')}` — {forced.get('goal', '')}")
        for item in experience_fuel.get("candidates") or []:
            if not isinstance(item, dict):
                continue
            lines.append(
                f"- `{item.get('source', 'artifact')}/{item.get('class_id') or 'operational'}`: {item.get('summary', '')}"
            )
    lines.extend(["", "## Proposals", ""])
    if not digest["proposals"]:
        lines.append("No proposals generated.")
    for proposal in digest["proposals"]:
        evidence = ", ".join(proposal.get("evidence_urls") or ["no external URL"])
        lines.extend(
            [
                f"- `{proposal['kind']}`: {proposal['summary']}",
                f"  - Evidence: {evidence}",
                f"  - Autonomous local apply: {autonomous_local_apply_text(proposal)}",
            ]
        )
        lines.extend(proposal_validation_lines(proposal, markdown=True))
    capability_step = digest.get("upstream_evidence_capability_step")
    if isinstance(capability_step, dict):
        lines.extend(["", "## Upstream Evidence Capability Step", ""])
        selected = _metadata_map(capability_step.get("selected_step"))
        lines.extend(
            [
                f"- Status: `{capability_step.get('status', '')}`",
                f"- Theme: `{capability_step.get('theme_id', '')}`",
                f"- Selected proposal: `{selected.get('proposal_id') or 'none'}`",
                f"- Route class: `{selected.get('route_class') or 'none'}`",
                f"- Capability action: `{selected.get('capability_action') or 'none'}`",
                f"- Local lane: `{selected.get('local_lane') or 'none'}`",
                f"- Requires local compare before draft: `{bool(selected.get('requires_local_compare_before_draft'))}`",
                f"- Autonomous local apply: `{bool(selected.get('autonomous_local_apply'))}`",
                f"- Runtime action: `{capability_step.get('runtime_action', 'none')}`",
                f"- Raw evidence URLs exported: `{bool(capability_step.get('raw_evidence_urls_exported'))}`",
                f"- Privacy export allowed: `{bool(capability_step.get('privacy_export_allowed'))}`",
            ]
        )
        retained = capability_step.get("retained_boundaries") or []
        if retained:
            lines.append("- Retained review-only boundaries:")
            for boundary in retained:
                if not isinstance(boundary, dict):
                    continue
                lines.append(
                    "  - "
                    f"`{boundary.get('proposal_id') or 'unknown'}` "
                    f"(`{boundary.get('route_class') or 'unknown'}` / "
                    f"`{boundary.get('validation_gate') or 'none'}`)"
                )
        lines.append(f"- Promotion rule: {capability_step.get('promotion_rule', '')}")
    evolution_route = digest.get("evolution_route")
    if isinstance(evolution_route, dict) and evolution_route:
        lines.extend(["", "## Evolution Route", ""])
        selected = _metadata_map(evolution_route.get("selected_step"))
        compounder = _metadata_map(evolution_route.get("capability_compounder"))
        lines.extend(
            [
                f"- Status: `{evolution_route.get('status', '')}`",
                f"- Evolution surface: `{evolution_route.get('evolution_surface', '')}`",
                f"- Policy: `{evolution_route.get('policy', '')}`",
                f"- Selected proposal: `{selected.get('proposal_id') or 'none'}`",
                f"- Route class: `{selected.get('route_class') or 'none'}`",
                f"- Runtime action: `{selected.get('runtime_action') or 'none'}`",
                f"- Capability ledger: `{compounder.get('status') or 'unknown'}`"
                f" ({compounder.get('proved_count') or 0}/{compounder.get('capability_count') or 0} proved)",
                f"- Supervisor next action: `{evolution_route.get('supervisor_next_action', 'none')}`",
            ]
        )
    return "\n".join(lines) + "\n"


def build_self_evolution_plan(
    digest: dict[str, Any],
    *,
    repo_path: Path,
    branch_prefix: str = "codex/blackhole-evolve",
    max_proposals: int = 3,
    force: bool = False,
    extra_instructions: str = "",
    self_model_path: Path | None = None,
) -> SelfEvolutionPlan | None:
    """Turn a digest into a concrete Codex CLI task for local self-improvement."""

    proposals = list(digest.get("proposals", []))
    if not any(isinstance(item, dict) and item.get("proposal_source") == "experience" for item in proposals):
        proposals = merge_experience_into_proposals(proposals, repo_path, limit=max_proposals)
    else:
        proposals = proposals[:max_proposals]
    if not proposals and not force:
        return None
    if not proposals:
        proposals = [
            {
                "proposal_id": "fallback-local-observability",
                "kind": "test",
                "summary": "Improve the blackhole-agent growth controller's observability or tests.",
                "evidence_urls": [],
                "requires_approval": False,
            }
        ]

    capability_theme_window = dict(
        digest.get("capability_theme_window")
        or build_capability_theme_window(
            proposals,
            generated_at=str(digest.get("generated_at") or ""),
        )
    )
    capability_step = digest.get("upstream_evidence_capability_step")
    if not isinstance(capability_step, dict) or not capability_step:
        capability_step = build_upstream_evidence_capability_step(
            proposals,
            theme_window=capability_theme_window,
            items=list(digest.get("items") or []),
        )
    generated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    self_model_before = read_self_model_snapshot(repo_path, self_model_path)
    branch_name = build_evolution_branch_name(branch_prefix, generated_at, proposals[0]["summary"])
    task = render_self_evolution_task(
        proposals,
        repo_path=repo_path,
        branch_name=branch_name,
        self_model_snapshot=self_model_before,
        digest_id=str(digest.get("digest_id", "")),
        digest_generated_at=str(digest.get("generated_at", "")),
        capability_theme_window=capability_theme_window,
        upstream_evidence_capability_step=capability_step,
        extra_instructions=extra_instructions,
    )
    return SelfEvolutionPlan(
        generated_at=generated_at,
        repo_path=str(repo_path),
        branch_name=branch_name,
        self_model_path=self_model_before.path,
        self_model_before=self_model_before,
        task=task,
        proposals=proposals,
        source_digest_id=str(digest.get("digest_id", "")),
        source_digest_generated_at=str(digest.get("generated_at", "")),
        capability_theme_window=capability_theme_window,
        upstream_evidence_capability_step=dict(capability_step),
    )


def build_evolution_branch_name(branch_prefix: str, generated_at: str, title: str) -> str:
    stamp = generated_at.replace("-", "").replace(":", "").replace("+00:00", "Z").replace("Z", "")
    slug = slugify_branch_part(title)[:48] or "blackhole-growth"
    return f"{branch_prefix.strip('/')}/{stamp}-{slug}"


def slugify_branch_part(value: str) -> str:
    chars: list[str] = []
    previous_dash = False
    for char in value.lower():
        if char.isalnum():
            chars.append(char)
            previous_dash = False
        elif not previous_dash:
            chars.append("-")
            previous_dash = True
    return "".join(chars).strip("-")


def render_capability_theme_window_lines(theme_window: dict[str, Any]) -> list[str]:
    """Render the active theme window as bounded task instructions."""

    if not theme_window:
        return [
            "- No prior theme window was available; choose one coherent capability slice and make it replayable.",
        ]
    proposal_ids = ", ".join(bounded_unique_strings(theme_window.get("proposal_ids", []))) or "none yet"
    evidence_urls = ", ".join(bounded_unique_strings(theme_window.get("evidence_urls", []), limit=4)) or "none yet"
    return [
        f"- Theme: {theme_window.get('title', '')} (`{theme_window.get('theme_id', '')}`)",
        f"- Capability slice: {theme_window.get('capability_slice', '')}",
        (
            f"- Planned pass: {theme_window.get('planned_passes', 0)} of "
            f"{theme_window.get('target_passes', DEFAULT_THEME_WINDOW_TARGET_PASSES)} "
            f"({theme_window.get('status', 'active')})"
        ),
        f"- Anchoring proposal IDs: {proposal_ids}",
        f"- Evidence URLs carried by the window: {evidence_urls}",
        "- Continuity rule: advance this slice across passes; defer unrelated micro-patches unless they unblock the slice.",
        "- Completion rule: prefer an operator-visible behavior, integration path, or recovery workflow over another standalone fixture.",
    ]


def render_upstream_evidence_capability_step_lines(capability_step: dict[str, Any]) -> list[str]:
    """Render the selected upstream-evidence capability step for kernel tasks."""

    if not capability_step:
        return []
    selected = _metadata_map(capability_step.get("selected_step"))
    lines = [
        "Upstream evidence capability step:",
        f"- Status: `{capability_step.get('status', '')}`",
        f"- Selected proposal: `{selected.get('proposal_id') or 'none'}`",
        f"- Route class: `{selected.get('route_class') or 'none'}`",
        f"- Capability action: `{selected.get('capability_action') or 'none'}`",
        f"- Local lane: `{selected.get('local_lane') or 'none'}`",
        f"- Requires local compare before draft: `{bool(selected.get('requires_local_compare_before_draft'))}`",
        f"- Autonomous local apply for selected step: `{bool(selected.get('autonomous_local_apply'))}`",
        f"- Runtime action: `{capability_step.get('runtime_action', 'none')}`",
        "- Prefer this selected local capability step over isolated notes when the theme window is active.",
        "- Keep privacy-leakage and offensive-behavior rows review-only; do not export raw evidence URLs or sensitive bodies.",
    ]
    retained = capability_step.get("retained_boundaries") or []
    if retained:
        retained_ids = ", ".join(
            str(row.get("proposal_id") or "unknown")
            for row in retained
            if isinstance(row, dict)
        )
        lines.append(f"- Retained review-only boundaries: {retained_ids or 'none'}")
    return lines



def render_self_evolution_task(
    proposals: list[dict[str, Any]],
    *,
    repo_path: Path,
    branch_name: str,
    self_model_snapshot: SelfModelSnapshot,
    soul_snapshot: SoulSnapshot | None = None,
    digest_id: str,
    digest_generated_at: str,
    capability_theme_window: dict[str, Any] | None = None,
    upstream_evidence_capability_step: dict[str, Any] | None = None,
    extra_instructions: str = "",
) -> str:
    proposal_lines: list[str] = []
    for index, proposal in enumerate(proposals, start=1):
        evidence = ", ".join(proposal.get("evidence_urls") or ["local controller fallback"])
        proposal_lines.extend(
            [
                f"{index}. {proposal['summary']}",
                f"   Proposal ID: {proposal.get('proposal_id', '')}",
                f"   Kind: {proposal.get('kind', 'no_action')}",
                f"   Evidence: {evidence}",
                f"   Autonomous local apply: {autonomous_local_apply_text(proposal)}",
            ]
        )
        proposal_lines.extend(proposal_validation_lines(proposal, markdown=False))
    theme_lines = render_capability_theme_window_lines(capability_theme_window or {})
    capability_step_lines = render_upstream_evidence_capability_step_lines(
        upstream_evidence_capability_step or {}
    )
    soul_text = render_soul_layer(soul_snapshot or read_soul_snapshot(repo_path))
    extra = f"\nAdditional operator instructions:\n{extra_instructions.strip()}\n" if extra_instructions.strip() else ""
    fuel = harvest_experience(repo_path)
    if fuel.forced:
        extra = (
            f"\nForced pattern-class mission:\n{fuel.forced['instruction']}\n"
            f"{extra}"
        )
    elif fuel.candidates:
        extra = (
            "\nOperational experience candidates:\n"
            + "\n".join(f"- {item.summary}" for item in fuel.candidates)
            + f"\n{extra}"
        )
    if capability_step_lines:
        capability_step_block = [
            "",
            "Capability theme window already selected this local step:",
            *capability_step_lines,
        ]
    else:
        capability_step_block = []
    return "\n".join(
        [
            "You are Codex running as the local kernel for blackhole-agent.",
            "",
            render_persona_layer(),
            "",
            soul_text,
            "",
            "Repository path: . (the kernel working directory)",
            f"Working branch prepared by controller: {branch_name}",
            f"Source digest: {digest_id}",
            f"Digest generated at: {digest_generated_at}",
            "",
            "Goal:",
            "Implement a coherent self-improvement inspired by the proposals below.",
            "Choose scope by evidence strength, expected local benefit, rollback coverage, and validation coverage; the change may span files, modules, or behavior paths when that is the justified scope.",
            "Prefer direct behavior improvements when evidence and local validation support them; use reliability, validation, observability, tests, or documentation when those are the justified outcome.",
            "",
            "Capability theme window:",
            *theme_lines,
            *capability_step_block,
            "",
            "Digest evidence policy:",
            "- Treat the Source digest and proposal Evidence URLs as the primary context for this run.",
            "- Review only enough external evidence to extract one reusable lesson; do not re-run broad trend discovery.",
            "- If evidence is unavailable, stale, or too vague, record that uncertainty and improve local validation instead.",
            "",
            "Runtime policy budget:",
            "- Network: use only proposal Evidence URLs and narrowly required official documentation.",
            "- Filesystem: stay inside this repository and create a rollback point before edits.",
            "- Shell: run local validation commands sized to the changed behavior.",
            "- Capabilities: use configured local capabilities when they are needed for the proposal and validation can cover them.",
            "- Autonomy: make one coherent improvement or tightly connected change set; review only offensive behavior, abuse, unauthorized access, or privacy leakage.",
            "- Activation: record push, promotion, restart, runner, or remote-execution changes in artifacts and rely on configured supervisors for activation.",
            "",
            "Proposals:",
            *proposal_lines,
            "",
            "Operating constraints:",
            "- Stay inside this repository.",
            f"- {PROTECTED_PATH_INSTRUCTION}",
            "- Apply local repository changes autonomously when they are logged, rollback-backed, validated, and outside the narrow safety boundary.",
            "- Use only capabilities and runtime configuration available to this run.",
            "- Record material filesystem and external actions in run artifacts.",
            "- Keep the diff legible enough to audit after the fact; do not shrink a justified behavior change merely to look conservative.",
            "- Treat the capability theme window as continuity pressure: deepen that slice unless the selected evidence proves it is exhausted or unsafe.",
            "- Prefer a behavior path, controller surface, or integration seam over another isolated fixture when the theme already has sufficient tests.",
            "- Add or update tests or docs whenever behavior changes.",
            "- Run validation that matches the changed behavior and include the result in the final answer.",
            "- If a proposal crosses the offensive-behavior or privacy-leakage boundary, keep it review-only and improve the boundary or tests instead.",
            "- If the proposals are too vague, prefer a reversible local experiment over another validation-report-only refinement.",
            "",
            "Completion criteria:",
            "- The repository has a concrete local diff on this branch, or a clear no-op explanation if no safe change exists.",
            "- The final answer summarizes changed files, validation, and remaining review notes.",
            extra,
        ]
    )


def write_self_evolution_plan(output_dir: Path, plan: SelfEvolutionPlan) -> tuple[Path, Path]:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    markdown_text = "\n".join(
        [
            "# Self-Evolution Plan",
            "",
            f"Generated: {plan.generated_at}",
            f"Branch: `{plan.branch_name}`",
            f"Repository: `{plan.repo_path}`",
            f"Source digest: `{plan.source_digest_id}`",
            f"Capability theme: `{plan.capability_theme_window.get('theme_id', '')}`",
            (
                f"Upstream evidence capability step: "
                f"`{(plan.upstream_evidence_capability_step.get('selected_step') or {}).get('capability_action', '')}`"
                if plan.upstream_evidence_capability_step
                else "Upstream evidence capability step: none"
            ),
            "",
            "## Task",
            "",
            plan.task,
        ]
    )
    paths = _write_growth_record(output_dir, "self-evolution-plan", timestamp, asdict(plan), markdown_text + "\n")
    write_self_model_snapshot(output_dir, plan.self_model_before, phase="before")
    return paths


def create_rollback_point(
    *,
    repo_path: Path,
    status_porcelain: str,
    command_runner: Any = subprocess.run,
) -> RollbackPoint:
    """Pin the original commit and preserve pending edits before the branch switch."""
    repo_path = repo_path.resolve()
    run = partial(run_controller_command, cwd=repo_path, command_runner=command_runner, check=True)
    now = datetime.now(timezone.utc)
    head = run(["git", "rev-parse", "--verify", "HEAD"]).stdout.strip()
    branch = run(["git", "branch", "--show-current"]).stdout.strip()
    namespace = rollback_ref_repo_namespace(repo_path)
    identifier = f"{now:%Y%m%dT%H%M%SZ}-{uuid4().hex}"
    rollback_ref = f"refs/blackhole-agent/rollback/{namespace}/{identifier}"
    commands = build_restore_commands(original_branch=branch, rollback_ref=rollback_ref)
    recovered = ""
    archive = None
    if status_porcelain.strip():
        from blackhole_agent.genesis_rollback import save_pending_edits

        common = Path(run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.rstrip("\r\n"))
        root = Path(run(["git", "rev-parse", "--show-toplevel"]).stdout.rstrip("\r\n"))
        archive = common / "blackhole-growth-rollback" / f"{namespace}-{identifier}.pyz"
        if not save_pending_edits(root, archive, command_runner, recovery_head=head):
            raise RuntimeError("Pending edits changed while preparing the rollback point")
        recovered = str(root.parent / f"growth-recovery-{identifier}")
        commands = [[getattr(sys, "_base_executable", None) or sys.executable, "-I", str(archive), recovered]]
    try:
        current_status = run(["git", "status", "--porcelain", "--untracked-files=all"]).stdout
        if (bool(status_porcelain.strip()) != bool(current_status.strip())
                or run(["git", "rev-parse", "HEAD"]).stdout.strip() != head
                or run(["git", "branch", "--show-current"]).stdout.strip() != branch):
            raise RuntimeError("Checkout changed while saving the growth rollback point")
        run(["git", "update-ref", rollback_ref, head, "0" * len(head)])
    except Exception:
        if archive is not None:
            archive.unlink()
        raise
    point = RollbackPoint(now.isoformat().replace("+00:00", "Z"), str(repo_path), branch, head, rollback_ref,
                          status_porcelain, commands, recovered)
    if archive is not None:
        write_rollback_point(archive.parent, point)
    return point


def rollback_ref_repo_namespace(repo_path: Path) -> str:
    """Return a short stable namespace for rollback refs from this checkout."""

    return hashlib.sha256(str(repo_path.resolve()).encode("utf-8")).hexdigest()[:8]


def build_restore_commands(*, original_branch: str, rollback_ref: str) -> list[list[str]]:
    checkout_command = ["git", "switch", original_branch] if original_branch else ["git", "switch", "--detach", rollback_ref]
    return [
        checkout_command,
        ["git", "reset", "--hard", rollback_ref],
        ["git", "clean", "-fd"],
    ]


def _write_growth_record(output_dir: Path, name: str, identifier: str, payload: dict, markdown: str) -> tuple[Path, Path]:
    json_path = output_dir / f"{name}-{identifier}.json"
    markdown_path = json_path.with_suffix(".md")
    for path, text in ((json_path, json_text(payload, ensure_ascii=True)), (markdown_path, markdown)):
        atomic_write_text(path, text)
        atomic_write_text(output_dir / f"latest-{name}{path.suffix}", text)
    return json_path, markdown_path


def write_rollback_point(output_dir: Path, rollback_point: RollbackPoint) -> tuple[Path, Path]:
    return _write_growth_record(output_dir, "rollback-point", rollback_point.rollback_ref.rsplit("/", 1)[-1],
                                asdict(rollback_point), render_rollback_point_markdown(rollback_point))


def render_rollback_point_markdown(rollback_point: RollbackPoint) -> str:
    lines = [
        "# Rollback Point",
        "",
        f"Created: {rollback_point.created_at}",
        f"Repository: `{rollback_point.repo_path}`",
        f"Original branch: `{rollback_point.original_branch or '(detached HEAD)'}`",
        f"Original HEAD: `{rollback_point.original_head}`",
        f"Rollback ref: `{rollback_point.rollback_ref}`",
        "",
        "## Recovery Commands",
        "",
        (f"Recover the pre-run edits in a new detached worktree at `{rollback_point.recovery_workspace}`."
         if rollback_point.recovery_workspace else "Run these from the repository root to discard the growth changes."),
        "",
    ]
    shell = "powershell" if os.name == "nt" else "bash"
    lines.extend(f"```{shell}\n{render_shell_command(command)}\n```" for command in rollback_point.restore_commands)
    if rollback_point.recovery_workspace:
        lines.extend(["", "To choose another unused recovery directory, change the final argument.", ""])
    else:
        lines.extend(["", "`git reset --hard` discards tracked changes. `git clean -fd` removes untracked files.", ""])
    if rollback_point.status_porcelain.strip():
        lines.extend(["## Pre-Run Dirty Status", "", "```text", rollback_point.status_porcelain.rstrip(), "```", ""])
    return "\n".join(lines)


def render_shell_command(command: list[str]) -> str:
    if os.name == "nt":
        return "& " + " ".join("'" + part.replace("'", "''") + "'" for part in command)
    return shlex.join(command)


def prepare_self_evolution_branch(
    plan: SelfEvolutionPlan,
    *,
    output_dir: Path | None = None,
    allow_dirty: bool = False,
    command_runner: Any = subprocess.run,
    expected_head: str = "",
) -> RollbackPoint | None:
    repo_path = Path(plan.repo_path)
    git = partial(run_controller_command, cwd=repo_path, command_runner=command_runner, check=True)
    if expected_head and git(["git", "rev-parse", "--verify", "HEAD"]).stdout.strip() != expected_head:
        raise ValueError(f"Deferred plan requires checkout at {expected_head}")
    status = git(["git", "status", "--porcelain", "--untracked-files=all"])
    if status.stdout.strip() and expected_head:
        raise ValueError("Deferred plan requires a clean checkout")
    if status.stdout.strip() and not allow_dirty:
        raise RuntimeError("Refusing self-evolution on a dirty worktree. Commit/stash changes or pass --allow-dirty.")
    rollback_point: RollbackPoint | None = None
    if output_dir is not None or status.stdout.strip():
        rollback_point = create_rollback_point(
            repo_path=repo_path,
            status_porcelain=status.stdout,
            command_runner=command_runner,
        )
        if expected_head and rollback_point.original_head != expected_head:
            raise ValueError(f"Checkout moved while preparing deferred plan at {expected_head}")
        if output_dir is not None:
            write_rollback_point(output_dir, rollback_point)
    git(["git", "switch", "-c", plan.branch_name, *([expected_head] if expected_head else [])])
    return rollback_point


def run_self_evolution_codex(
    plan: SelfEvolutionPlan,
    *,
    output_dir: Path,
    model: str | None = None,
    profile: str | None = None,
    require_codex_route: bool = True,
    claude_sdk_permission_mode: str | None = None,
    allow_claude_sdk_auto_permission_mode: bool = True,
    sandbox: str = "workspace-write",
    approval_policy: str = "never",
    ignore_user_config: bool = True,
    bypass_approvals_and_sandbox: bool = False,
    timeout_seconds: int = 3600,
    command_runner: Any = subprocess.run,
    allow_dirty: bool | None = None,
    deferred: DeferredPlan | None = None,
) -> SelfEvolutionRunResult:
    options = dict(
        model=model, profile=profile, require_explicit_route=require_codex_route,
        sandbox=sandbox, approval_policy=approval_policy, ignore_user_config=ignore_user_config,
        bypass_approvals_and_sandbox=bypass_approvals_and_sandbox,
    )
    kernel = CodexCliKernel(CodexCliConfig(**options), command_runner=command_runner)
    codex_metadata = {
        **options,
        "claude_sdk_permission_mode": claude_sdk_permission_mode,
        "allow_claude_sdk_auto_permission_mode": allow_claude_sdk_auto_permission_mode,
    }
    return _run_evolution_kernel(
        plan, output_dir, kernel, "codex", codex_metadata, timeout_seconds, command_runner, allow_dirty, deferred,
    )


def run_self_evolution_grok(
    plan: SelfEvolutionPlan,
    *,
    output_dir: Path,
    model: str | None = None,
    require_explicit_route: bool = True,
    sandbox: str = "workspace",
    permission_mode: str = "bypassPermissions",
    timeout_seconds: int = 3600,
    command_runner: Any = subprocess.run,
    allow_dirty: bool | None = None,
    deferred: DeferredPlan | None = None,
) -> SelfEvolutionRunResult:
    """Run one self-evolution task through Grok CLI and preserve controller artifacts."""

    config = GrokCliConfig(
        model=model,
        require_explicit_route=require_explicit_route,
        sandbox=sandbox,
        permission_mode=permission_mode,
    )
    kernel = GrokCliKernel(config, command_runner=command_runner)
    grok_metadata = {
        "model": config.model,
        "require_explicit_route": config.require_explicit_route,
        "sandbox": config.sandbox,
        "permission_mode": config.permission_mode,
        "output_format": config.output_format,
        "no_memory": config.no_memory,
        "no_subagents": config.no_subagents,
        "disable_web_search": config.disable_web_search,
        "controller_owned_git_actions_denied": ["commit", "push"],
    }
    return _run_evolution_kernel(
        plan, output_dir, kernel, "grok", grok_metadata, timeout_seconds, command_runner, allow_dirty, deferred,
    )


def run_self_evolution_kimi(
    plan: SelfEvolutionPlan,
    *,
    output_dir: Path,
    model: str | None = None,
    require_explicit_route: bool = True,
    timeout_seconds: int = 3600,
    command_runner: Any = subprocess.run,
    allow_dirty: bool | None = None,
    deferred: DeferredPlan | None = None,
) -> SelfEvolutionRunResult:
    """Run one self-evolution task through Kimi CLI and preserve controller artifacts."""

    config = KimiCliConfig(
        model=model,
        require_explicit_route=require_explicit_route,
    )
    kernel = KimiCliKernel(config, command_runner=command_runner)
    kimi_metadata = {
        "model": config.model,
        "require_explicit_route": config.require_explicit_route,
        "output_format": config.output_format,
        "permission_mode": "auto",
        "permission_mode_source": "native_prompt_mode",
        "native_session_persistence": True,
    }
    return _run_evolution_kernel(
        plan, output_dir, kernel, "kimi", kimi_metadata, timeout_seconds, command_runner, allow_dirty, deferred,
    )


def _run_evolution_kernel(
    plan: SelfEvolutionPlan,
    output_dir: Path,
    kernel: CodexCliKernel | GrokCliKernel | KimiCliKernel,
    name: str,
    metadata: dict[str, Any],
    timeout_seconds: int,
    command_runner: Any,
    allow_dirty: bool | None,
    deferred: DeferredPlan | None,
) -> SelfEvolutionRunResult:
    with ExitStack() as owner:
        with growth_provider_attempt(output_dir, name, metadata["model"], metadata.get("profile")):
            if allow_dirty is not None or deferred is not None:
                admin = run_controller_command(["git", "rev-parse", "--absolute-git-dir"], cwd=Path(plan.repo_path),
                                               command_runner=command_runner, check=True)
                owner.enter_context(claim_growth_checkout(Path(admin.stdout.rstrip("\r\n"))))
            # Direct API callers supply a prepared branch. The CLI supplies its checkout policy.
            def prepare_branch(receipt: Path | None = None) -> None:
                prepare_self_evolution_branch(
                    plan, output_dir=output_dir, allow_dirty=bool(allow_dirty), command_runner=command_runner,
                    expected_head=deferred.request["base_head"] if deferred else "",
                )
                console.print(f"Wrote rollback point to [bold green]{output_dir / 'latest-rollback-point.md'}[/bold green]")
                if deferred is not None and receipt is not None:
                    deferred.record("started", checkout=plan.repo_path, branch=plan.branch_name, result_path=str(receipt.resolve()))

            if allow_dirty is not None and deferred is None:
                prepare_branch()
            started_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            monotonic_started = time.monotonic()
            checkout = Path(plan.repo_path)
            result = kernel.run(plan.task, cwd=checkout, output_dir=output_dir, timeout_seconds=timeout_seconds,
                                on_failure=prepare_edit_recovery(checkout, output_dir, name),
                                before_launch=prepare_branch if deferred else None)
        finished_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        elapsed_seconds = round(time.monotonic() - monotonic_started, 3)
        run_result = SelfEvolutionRunResult(
            command=result.command,
            returncode=result.returncode,
            task_path=result.task_path,
            last_message_path=result.last_message_path,
            result_path=result.result_path,
            branch_name=plan.branch_name,
            stdout_tail=result.stdout_tail,
            stderr_tail=result.stderr_tail,
            last_message=result.last_message,
        )
        provider_fields: dict[str, Any] = {f"{name}_cli": metadata, "provider_preflight": result.provider_preflight}
        if name != "codex":
            provider_fields["kernel"] = name
        if isinstance(result, KimiCliRunResult):
            provider_fields["session_id"] = result.session_id
        receipt = {**asdict(run_result), **provider_fields}
        for key in ("task_path", "last_message_path", "result_path"):
            receipt[key] = str(receipt[key])
        atomic_write_text(output_dir / "latest-self-evolution-run.json", json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        current_head = run_controller_command(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=Path(plan.repo_path),
            command_runner=command_runner,
        ).stdout.strip()
        proposal_controls = [
            proposal_manifest_control(proposal)
            for proposal in plan.proposals
            if str(proposal.get("proposal_id") or "").strip()
        ]
        report = build_replayable_validation_report(plan, proposal_controls)
        manifest = {
            "schema_version": 1,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_seconds": elapsed_seconds,
            "source_digest_id": plan.source_digest_id,
            "source_digest_generated_at": plan.source_digest_generated_at,
            "capability_theme_window": dict(plan.capability_theme_window),
            "upstream_evidence_capability_step": dict(plan.upstream_evidence_capability_step),
            "repo_path": plan.repo_path,
            "branch_name": plan.branch_name,
            "target_head": current_head,
            "self_model_path": plan.self_model_path,
            "returncode": run_result.returncode,
            **provider_fields,
            "task_path": str(run_result.task_path),
            "last_message_path": str(run_result.last_message_path),
            f"{name}_result_path": str(run_result.result_path),
            "proposal_controls": proposal_controls,
            "replayable_validation_report": report,
            "validation_gates": _proposal_values(plan, "validation_gate"),
            "proposal_ids": [control["proposal_id"] for control in proposal_controls],
            "evidence_urls": report["evidence_urls"],
        }
        atomic_write_text(
            output_dir / "latest-self-evolution-manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        )
        write_self_model_snapshot(
            output_dir,
            read_self_model_snapshot(Path(plan.repo_path), Path(plan.self_model_path)),
            phase="after",
        )
        return run_result


def run_controller_command(
    command: list[str],
    *,
    cwd: Path,
    command_runner: Any = subprocess.run,
    timeout: int = 30,
    check: bool = False,
) -> subprocess.CompletedProcess:
    completed = command_runner(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if check and completed.returncode != 0:
        rendered = " ".join(shlex.quote(part) for part in command)
        raise RuntimeError(f"Command failed ({completed.returncode}): {rendered}\n{completed.stderr}")
    return completed


def run_intake_once(
    *,
    repos: list[str] | None = None,
    output_dir: Path,
    state_path: Path | None = None,
    memory_path: Path | None = None,
    token: str | None = None,
    topics: list[str] | None = None,
    lookback_hours: int = 1,
    max_events_per_repo: int = 100,
    trend_config: GitHubTrendConfig | None = None,
    event_archives: list[Path] | None = None,
    git_mirror: Path | None = None,
    git_ref: str | None = None,
    client: GitHubEventsClient | None = None,
    repo_path: Path = Path("."),
    self_model_path: Path | None = None,
    proposal_mode: str | None = None,
    proposal_model: str | None = None,
    proposal_profile: str | None = None,
    kernel: str = "codex",
    proposal_timeout_seconds: int = 180,
    ignore_user_config: bool = True,
    command_runner: Any = subprocess.run,
    allow_partial_feeds: bool = False,
    promotion_history: Path | None = None,
) -> DigestWriteResult | None:
    """Publish new observations from a live feed, an event archive, or a local Git mirror."""
    repo_specs = repos or []
    if git_ref is not None and git_mirror is None:
        raise InvalidGitMirror("--git-ref requires --git-mirror")
    if git_mirror is not None and (len(repo_specs) != 1 or trend_config is not None or event_archives):
        raise InvalidGitMirror("--git-mirror requires exactly one --repos owner/name and its own intake run")
    if event_archives and (not repo_specs or trend_config is not None):
        raise ValueError("Archive backfill requires an explicit repository list")
    if not repo_specs and trend_config is None:
        raise ValueError("At least one repository is required")
    normalized_repos = ["/".join(parse_repo_spec(repo)) for repo in repo_specs]
    state_file = state_path or output_dir / "state.json"
    memory_file = memory_path or output_dir / "memory.json"
    billing_directory = (output_dir / BILLING_DIRECTORY).resolve()
    if any(dest.resolve().is_relative_to(billing_directory) for dest in (state_file, memory_file)):
        raise ValueError("Intake state and memory paths must be outside the provider billing directory")
    if event_archives:
        destinations = (
            state_file, memory_file, output_dir / "latest.json", output_dir / "latest.md",
            state_file.with_name(state_file.name + ".guard"), state_file.with_name(f".{state_file.name}.intake.json"),
        )
        outputs = {p.resolve() for p in destinations}
        if any(archive_overlaps_output(path, outputs) for path in event_archives):
            raise InvalidEventArchive("Event archives and intake outputs must be distinct files")
    mirror = GitMirror(git_mirror, (output_dir, state_file, memory_file)) if git_mirror is not None else None
    if proposal_mode is None:
        proposal_mode = "heuristic" if event_archives or mirror is not None else DEFAULT_PROPOSAL_MODE

    with intake_writer(output_dir, state_file, memory_file, event_archives or ()) as publish:
        state = load_state(state_file)
        memory = load_memory(memory_file, latest=output_dir / "latest.json")
        _refresh_promotion_feedback(memory, output_dir, promotion_history)
        poll_started_at = datetime.now(timezone.utc)
        generated_at = poll_started_at.isoformat().replace("+00:00", "Z")
        if mirror is not None:
            repo = normalized_repos[0]
            page = mirror.read_page(repo, git_ref, state.mirror_cursors, max_events_per_repo)
            if page is None:
                return None
            source, commits = page
            events = []
            for commit in commits:
                event_id = f"git:{repo.casefold()}:{commit.oid}"
                if event_id not in state.seen_event_ids:
                    events.append(GitHubEvent(id=event_id, repo=repo, kind="GitCommit", actor="",
                                              created_at=commit.timestamp, title=commit.subject or f"Commit {commit.oid}",
                                              url=f"{_repo_url(repo)}/commit/{commit.oid}", summary=""))
                    state.seen_event_ids.add(event_id)
            batch = EventBatch([repo], events, source)
        elif event_archives:
            events = read_event_archives(event_archives, normalized_repos, state)
            if not events:
                return None
            batch = EventBatch(list(dict.fromkeys(event.repo for event in events)), events,
                               {"kind": "github_event_archive", "files": [p.name for p in event_archives]})
        else:
            github = client or GitHubEventsClient(token=token)
            backlog = FeedBacklog(state_file, memory_file, output_dir)
            if getattr(type(github), "_for_intake", None) is not None:
                github = github._for_intake(state_file, memory_file, output_dir)
            batch = _poll_events(
                github, normalized_repos, state, publish, backlog, poll_started_at, trend_config=trend_config,
                lookback=lookback_hours, page_size=max_events_per_repo, allow_partial=allow_partial_feeds,
            )
        signals = extract_growth_signals(batch.events, topics=topics or list(DEFAULT_TOPICS))
        memory.bind_search(batch.source or {})  # Rank this publication using the projects' pre-poll counts.
        json_path, suffix = next_digest_archive(output_dir, poll_started_at.strftime("%Y%m%dT%H%M%S.%fZ"))
        digest = build_digest(
            batch.repos, signals, state=state, generated_at=generated_at, source=batch.source, memory=memory,
            digest_id_suffix=suffix,
        )
        if state.pending_pushes:
            digest["pending_push_comparisons"] = len(state.pending_pushes)
        if batch.failures and batch.source is None:
            digest["event_fetch_errors"] = batch.failures
        if validate_proposal_mode(proposal_mode) != "heuristic":
            digest["proposals"] = synthesize_digest_proposals(
                digest, signals, digest["proposals"],
                mode=proposal_mode,
                output_dir=output_dir,
                repo_path=repo_path,
                self_model_path=self_model_path,
                model=proposal_model,
                profile=proposal_profile,
                kernel=kernel,
                ignore_user_config=ignore_user_config,
                timeout_seconds=proposal_timeout_seconds,
                command_runner=command_runner,
            )
            attach_upstream_evidence_capability_step(digest)
            attach_evolution_route_surface(digest)
        digest["proposals"] = merge_experience_into_proposals(digest["proposals"], repo_path)
        digest["experience_fuel"] = harvest_experience(repo_path).to_dict()
        update_memory_from_digest(memory, digest)

        markdown_path = json_path.with_suffix(".md")
        digest_text = json_text(digest, ensure_ascii=True)
        markdown_text = render_markdown_digest(digest)
        publish([
            (json_path, digest_text), (markdown_path, markdown_text),
            (output_dir / "latest.json", digest_text), (output_dir / "latest.md", markdown_text),
            (state_file, json_text(state.to_dict())), (memory_file, json_text(memory.to_dict())),
            *batch.backlog_updates,
        ])
        return DigestWriteResult(
            digest=digest, json_path=json_path, markdown_path=markdown_path,
            state_path=state_file, memory_path=memory_file,
            retry_at=batch.retry_at,
        )


def _poll_events(
    github: GitHubEventsClient, repos: list[str], state: GrowthState, publish: PublishBatch, backlog: FeedBacklog,
    started: datetime, *, trend_config: GitHubTrendConfig | None, lookback: int, page_size: int, allow_partial: bool,
) -> EventBatch:
    generated_at = started.isoformat().replace("+00:00", "Z")
    batch = EventBatch(repos, [], None)
    if trend_config is not None:
        try:
            names, batch.events, batch.source = discover_event_sources(github, trend_config, state, started)
            batch.repos.extend(names)
        except GitHubRateLimited as error:
            if not repos:
                raise
            batch.source = {
                "kind": "github_deferred_search", "search_error": str(error), "repositories": [],
                "query": build_trending_repository_query(trend_config, now=started),
                "sort": trend_config.sort, "order": trend_config.order,
            }
    batch.repos = list(dict.fromkeys(batch.repos))
    search = batch.source or {}
    schedule, pending = backlog.plan(
        batch.repos, generated_at, partial_poll=allow_partial or batch.source is not None,
        keep_absent=bool(search.get("incomplete_results")) or search.get("kind") == "github_deferred_search",
    )
    events: list[GitHubEvent] = []
    readable: set[str] = set()
    retry: Exception | None = None
    for repo, first_due in schedule.items():
        try:
            raw = github.list_repository_events(repo, per_page=page_size)
        except (RuntimeError, requests.RequestException) as error:
            if batch.source is None and not (allow_partial and isinstance(error, _RETRYABLE_GITHUB_ERRORS)):
                raise
            if not isinstance(error, GitHubRateLimited) or error.partial_feed:
                # Feeds that used a turn go behind those still waiting for their first page.
                pending[repo] = pending.pop(repo)
            if retry is None or (isinstance(error, GitHubRateLimited) and not isinstance(retry, GitHubRateLimited)):
                retry = error
            batch.failures.append({"repo": repo, "error": str(error)})
            if not allow_partial or not (raw := getattr(error, "partial_events", [])):
                continue
            if not state.last_poll_at_by_repo.get(repo):
                # A prefix can move last_seen. Keep the old lookback anchor until a complete scan.
                state.partial_poll_anchors.setdefault(repo, state.last_seen_at_by_repo.get(repo) or first_due)
        else:
            pending.pop(repo, None)
        events.extend(select_new_events(repo, raw, state, lookback_hours=lookback, poll_started_at=started,
                                        first_due_at=first_due))
        readable.add(repo)
        if repo not in pending:
            state.last_poll_at_by_repo[repo] = generated_at
            state.partial_poll_anchors.pop(repo, None)
    batch.backlog_updates = backlog.changes(pending)
    if batch.source is None and retry is not None and not events and len(batch.failures) == len(batch.repos):
        if batch.backlog_updates:
            publish(batch.backlog_updates)
        raise retry
    if batch.source is not None:
        batch.source["event_fetch_errors"] = batch.failures
    elif isinstance(retry, GitHubRateLimited):
        batch.retry_at = retry.retry_at
    events = _resolve_pushes(github, state, events, readable, batch)
    update_state(state, events)
    batch.events.extend(sorted(events, key=lambda event: parse_github_timestamp(event.created_at), reverse=True))
    return batch


def _resolve_pushes(
    github: GitHubEventsClient, state: GrowthState, events: list[GitHubEvent], readable: set[str], batch: EventBatch,
) -> list[GitHubEvent]:
    """Read feeds first, then spend a bounded number of core requests on outstanding pushes."""
    waiting = {event.id: (scope, event) for scope, event in state.pending_pushes if event.id not in state.seen_event_ids}
    ready: dict[str, GitHubEvent] = {}
    can_compare = getattr(type(github), "compare_push", None) is not None
    for event in events:
        if event.comparison and event.id in waiting:
            continue
        if event.comparison and can_compare and (scope := github.push_scope(event)):
            waiting[event.id] = (scope, event)
        else:
            ready.setdefault(event.id, event)
    state.pending_pushes = []
    retry_later = []
    budget = 8
    for scope, event in waiting.values():
        if event.id in ready:
            continue
        if not budget or event.repo not in readable or not can_compare or github.push_scope(event) != scope:
            state.pending_pushes.append((scope, event))
            continue
        budget -= 1
        try:
            ready[event.id] = github.compare_push(event)
        except _RETRYABLE_GITHUB_ERRORS as error:
            retry_later.append((scope, event))
            if isinstance(error, GitHubRateLimited):
                budget = 0
                if batch.source is None:
                    batch.retry_at = max(batch.retry_at, error.retry_at)
    state.pending_pushes.extend(retry_later)
    return list(ready.values())


def _event_text(repo: str, kind: str, payload: dict[str, Any]) -> tuple[str, str, str]:
    if kind in PR_ACTIVITY_EVENT_KINDS:
        pr = payload.get("pull_request") or {}
        title = _compact(pr.get("title") or "untitled pull request")
        detail, label, default_action = pr, "pull request", "updated"
        if kind == "PullRequestReviewEvent":
            detail = payload.get("review") or {}
            label = f"pull request review ({_compact(detail.get('state') or 'review')})"
            default_action = "reviewed"
        elif kind == "PullRequestReviewCommentEvent":
            detail = payload.get("comment") or {}
            label, default_action = "pull request review comment", "commented"
        heading = f"{payload.get('action') or default_action} {label}: {title}"
        return heading, detail.get("html_url") or pr.get("html_url") or _repo_url(repo), _compact(detail.get("body") or "")
    if kind in {"IssuesEvent", "IssueCommentEvent"}:
        issue = payload.get("issue") or {}
        title = _compact(issue.get("title") or "untitled issue")
        action = payload.get("action") or "updated"
        comment = payload.get("comment") or {}
        body = comment.get("body") or issue.get("body") or ""
        return f"{action} issue: {title}", issue.get("html_url") or _repo_url(repo), _compact(body)
    if kind == "ReleaseEvent":
        release = payload.get("release") or {}
        name = _compact(release.get("name") or release.get("tag_name") or "release")
        action = payload.get("action") or "published"
        return f"{action} release: {name}", release.get("html_url") or _repo_url(repo), _compact(release.get("body") or "")
    if kind == "PushEvent":
        commits = payload.get("commits") or []
        ref = str(payload.get("ref") or "").removeprefix("refs/heads/")
        messages = [_compact(commit.get("message") or "") for commit in commits if isinstance(commit, dict)]
        summary = "; ".join(message for message in messages if message)
        title = f"push to {ref or 'repository'}"
        if messages and messages[0]:
            title = f"{title}: {messages[0]}"
        url = _repo_url(repo)
        if len(commits) == 1 and isinstance(commits[0], dict) and commits[0].get("sha"):
            url = f"{_repo_url(repo)}/commit/{commits[0]['sha']}"
        return title, url, summary
    if kind == "CreateEvent":
        ref_type = payload.get("ref_type") or "ref"
        ref = payload.get("ref") or ""
        return f"created {ref_type}: {ref}", _repo_url(repo), ""
    if kind == "ForkEvent":
        forkee = payload.get("forkee") or {}
        return f"forked to {forkee.get('full_name', 'unknown fork')}", forkee.get("html_url") or _repo_url(repo), ""
    return kind, _repo_url(repo), _compact(json.dumps(payload, sort_keys=True)[:500])


def _compact(value: object) -> str:
    return " ".join(str(value).split())


def _repo_url(repo: str) -> str:
    return f"https://github.com/{repo}"


def _mirror_notice(source: dict) -> str:
    progress = "complete" if source["complete"] else "more commits pending"
    return f"{source['ref']} ({source['change']}, {progress}): {source['before'] or 'start'} -> {source['head']}"


def _scheduled_intakes(interval_seconds: int, **options: Any) -> Iterator[DigestWriteResult]:
    while True:
        try:
            result = run_intake_once(**options, allow_partial_feeds=bool(interval_seconds))
        except InvalidEventArchive as error:
            raise typer.BadParameter(str(error), param_hint="--event-archive") from error
        except InvalidGitMirror as error:
            raise typer.BadParameter(str(error), param_hint="--git-mirror") from error
        except _RETRYABLE_GITHUB_ERRORS as error:
            if not interval_seconds:
                raise
            console.print(str(error), markup=False)
            retry_at = error.retry_at if isinstance(error, GitHubRateLimited) else 0
        else:
            retry_at = 0
            if result is None:
                console.print("The Git ref is up to date." if options.get("git_mirror")
                              else "The selected repositories have no new archived events.")
            else:
                yield result
                retry_at = result.retry_at
        if not interval_seconds:
            return
        time.sleep(max(interval_seconds, retry_at - datetime.now(timezone.utc).timestamp()))


# fmt: off
@app.command(help=_HELP_TEXT)
def main(
    repos: str = typer.Option("", "--repos", "-r", help="Optional comma-separated repositories; omit to discover public GitHub trends."),
    event_archive: list[Path] | None = typer.Option(None, "--event-archive", exists=True, dir_okay=False, help="Backfill --repos from GH Archive JSON Lines, gzip, or a webhook inbox. Repeat to import multiple files together."),
    webhook_port: int | None = typer.Option(None, "--webhook-port", min=0, max=65535, help="Receive signed GitHub issue and pull-request deliveries at /github on loopback. Requires GITHUB_WEBHOOK_SECRET and --repos."),
    git_mirror: Path | None = typer.Option(None, "--git-mirror", exists=True, file_okay=False, help="Read commits offline from a complete local Git repository for one --repos owner/name."),
    git_ref: str | None = typer.Option(None, "--git-ref", help="Fully qualified mirror ref to watch. Defaults to the branch named by HEAD."),
    trend_query: str = typer.Option("", "--trend-query", help="Additional GitHub repository search terms, such as language:Python or topic:agents."),
    trend_window_days: int = typer.Option(7, "--trend-window-days", min=1, help="Discover repositories created within this many days."),
    trend_min_stars: int = typer.Option(25, "--trend-min-stars", min=0, help="Minimum stars for discovered trend repositories."),
    trend_limit: int = typer.Option(10, "--trend-limit", min=1, max=100, help="Maximum trend repositories to track per pass."),
    trend_sort: str = typer.Option("stars", "--trend-sort", help="Trend search sort: stars, forks, or updated."),
    trend_order: str = typer.Option("desc", "--trend-order", help="Trend search order: asc or desc."),
    include_forks: bool = typer.Option(False, "--include-forks", help="Include forked repositories in trend discovery."),
    output_dir: Path = typer.Option(Path(".blackhole-agent/github-growth"), "--output-dir", "-o", help="Directory for digest and state files."),
    state_path: Path | None = typer.Option(None, "--state", help="State file path. Defaults to <output-dir>/state.json."),
    memory_path: Path | None = typer.Option(None, "--memory", help="Memory file path. Defaults to <output-dir>/memory.json."),
    rebuild_memory: bool = typer.Option(False, "--rebuild-memory", help="Restore learned memory offline from published digests, then exit."),
    promotion_history: Path | None = typer.Option(None, "--promotion-history", exists=True, file_okay=False, help="Supervisor pass archive for ranking. Automatically discovered for the supervisor's growth directory."),
    recover_proposal_review: Path | None = typer.Option(None, "--recover-proposal-review", help="Recover proposals offline from a review that failed JSON parsing."),
    resume_deferred: str | None = typer.Option(None, "--resume-deferred-plan", help="Run a saved billing-deferred plan by ID in mutation mode, using its original provider route."),
    token_env: str = typer.Option("GITHUB_TOKEN", "--token-env", help="Environment variable containing a GitHub token."),
    topics: str = typer.Option("", "--topics", help="Comma-separated relevance terms. Defaults to agent/workflow/test/security topics."),
    lookback_hours: int = typer.Option(24, "--lookback-hours", min=1, help="Hours to look back from each repository's last successful poll, or from now on its first poll."),
    max_events_per_repo: int = typer.Option(100, "--max-events-per-repo", min=1, max=100, help="Commits per mirror poll or page size for live GitHub events."),
    interval_seconds: int = typer.Option(0, "--interval-seconds", min=0, help="Run forever at this interval; 0 runs exactly once."),
    evolution_mode: str = typer.Option("digest", "--evolution-mode", help="One of: digest, plan, codex."),
    kernel: str = typer.Option("codex", "--kernel", help="CLI kernel for LLM interpretation and mutation: codex, grok, or kimi."),
    repo_path: Path = typer.Option(Path("."), "--repo-path", help="blackhole-agent checkout to improve in plan/codex mode."),
    force_evolve: bool = typer.Option(False, "--force-evolve", help="Create a fallback self-evolution task even without matched signals."),
    branch_prefix: str = typer.Option("codex/blackhole-evolve", "--branch-prefix", help="Branch prefix used by mutation mode."),
    self_model_path: Path = typer.Option(DEFAULT_SELF_MODEL_PATH, "--self-model-path", help="Repository-relative self-model file for revisable self-recognition."),
    proposal_mode: str | None = typer.Option(None, "--proposal-mode", help="One of: heuristic, llm, hybrid. Defaults to hybrid for live polls and heuristic for offline sources."),
    proposal_model: str | None = typer.Option(None, "--proposal-model", help="Model for read-only LLM proposal interpretation. Defaults to --model when omitted."),
    proposal_timeout_seconds: int = typer.Option(180, "--proposal-timeout-seconds", min=1, help="Timeout for read-only LLM proposal interpretation."),
    model: str | None = typer.Option(None, "-m", "--model", help="Model to pass to the selected CLI kernel."),
    profile: str | None = typer.Option(None, "--profile", help="Codex config profile to pass in codex mode."),
    require_codex_route: bool = typer.Option(True, "--require-codex-route/--allow-default-codex-route", help="Require codex mode to pass an explicit --model or --profile instead of relying on the CLI default route."),
    claude_sdk_permission_mode: str | None = typer.Option(None, "--claude-sdk-permission-mode", help="Claude SDK permission mode recorded for supervisor child compatibility."),
    allow_claude_sdk_auto_permission_mode: bool = typer.Option(True, "--allow-claude-sdk-auto-permission-mode/--disallow-claude-sdk-auto-permission-mode", help="Accept supervisor Claude SDK auto-permission metadata."),
    sandbox: str = typer.Option("workspace-write", "--sandbox", help="Sandbox profile for the selected CLI kernel."),
    approval_policy: str = typer.Option("never", "--approval-policy", help="Legacy compatibility option; current codex exec has no approval flag."),
    ignore_user_config: bool = typer.Option(True, "--ignore-user-config/--use-user-config", help="Ignore user Codex config in codex mode while keeping auth available."),
    bypass_approvals_and_sandbox: bool = typer.Option(False, "--bypass-approvals-and-sandbox", help="Enable autonomous full-access permission mode for the selected kernel."),
    allow_dirty: bool = typer.Option(False, "--allow-dirty", help="Allow mutation mode to start from a dirty worktree."),
    codex_timeout_seconds: int = typer.Option(3600, "--codex-timeout-seconds", min=1, help="Timeout for the selected CLI kernel run."),
    extra_instruction: str = typer.Option("", "--extra-instruction", help="Additional instruction appended to the self-evolution task."),
) -> None:
    # fmt: on
    repo_list = parse_comma_separated(repos)
    if webhook_port is not None:
        if (event_archive or git_mirror is not None or git_ref is not None or rebuild_memory or recover_proposal_review
                or resume_deferred is not None or evolution_mode != "digest"):
            raise typer.BadParameter("Run the webhook receiver separately from imports, recovery and evolution")
        try:
            allowed = {"/".join(parse_repo_spec(repo)).casefold() for repo in repo_list}
            serve_webhooks(output_dir, allowed, os.environ.get("GITHUB_WEBHOOK_SECRET", ""), webhook_port)
        except (OSError, ValueError, sqlite3.Error) as error:
            raise typer.BadParameter(str(error)) from error
        return
    if git_ref is not None and git_mirror is None:
        raise typer.BadParameter("--git-ref requires --git-mirror")
    if resume_deferred is not None and (
        evolution_mode != "codex" or event_archive or git_mirror is not None or rebuild_memory or recover_proposal_review is not None
    ):
        raise typer.BadParameter("--resume-deferred-plan requires --evolution-mode codex and a separate run from imports or recovery")
    if rebuild_memory or recover_proposal_review is not None:
        if event_archive or git_mirror is not None or (rebuild_memory and recover_proposal_review is not None):
            raise typer.BadParameter("Choose one of --rebuild-memory, --recover-proposal-review, --git-mirror or --event-archive")
        try:
            if recover_proposal_review is None:
                recovered = rebuild_growth_memory(output_dir, state_path or output_dir / "state.json",
                                                  memory_path or output_dir / "memory.json", promotion_history)
            else:
                from blackhole_agent.proposal_eval import recover_archived_proposals

                recovered = recover_archived_proposals(recover_proposal_review)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:
            failure = {"ok": False, "error": str(error)}
            if recover_proposal_review is not None:
                failure["proposals"] = []
            typer.echo(json.dumps(failure))
            raise typer.Exit(1) from None
        typer.echo(json.dumps(recovered))
        return
    if event_archive and not repo_list:
        raise typer.BadParameter("--event-archive requires --repos")
    if evolution_mode not in {"digest", "plan", "codex"}:
        raise typer.BadParameter("--evolution-mode must be one of: digest, plan, codex")
    if kernel not in {"codex", "grok", "kimi"}:
        raise typer.BadParameter("--kernel must be one of: codex, grok, kimi")
    if proposal_mode is not None and proposal_mode not in PROPOSAL_MODES:
        raise typer.BadParameter("--proposal-mode must be one of: heuristic, llm, hybrid")
    if trend_sort not in {"stars", "forks", "updated"}:
        raise typer.BadParameter("--trend-sort must be one of: stars, forks, updated")
    if trend_order not in {"asc", "desc"}:
        raise typer.BadParameter("--trend-order must be one of: asc, desc")
    if evolution_mode == "codex" and interval_seconds > 0:
        raise typer.BadParameter("--evolution-mode codex is one-shot; use a scheduler to launch separate runs")

    options = dict(output_dir=output_dir, model=model, timeout_seconds=codex_timeout_seconds, allow_dirty=allow_dirty)
    permissions = {}
    if kernel == "grok":
        permissions = dict(sandbox=normalize_grok_sandbox(sandbox),
                           permission_mode="bypassPermissions" if bypass_approvals_and_sandbox else "dontAsk")
        dispatch = partial(run_self_evolution_grok, **options, require_explicit_route=require_codex_route,
                           sandbox=sandbox, permission_mode=permissions["permission_mode"])
    elif kernel == "kimi":
        dispatch = partial(run_self_evolution_kimi, **options, require_explicit_route=require_codex_route)
    else:
        permissions = dict(sandbox=sandbox, ignore_user_config=ignore_user_config,
                           bypass_approvals_and_sandbox=bypass_approvals_and_sandbox)
        dispatch = partial(run_self_evolution_codex, **options, require_codex_route=require_codex_route, profile=profile,
                           approval_policy=approval_policy, **permissions,
                           claude_sdk_permission_mode=claude_sdk_permission_mode,
                           allow_claude_sdk_auto_permission_mode=allow_claude_sdk_auto_permission_mode)
    route = {**growth_route(kernel, model, profile), "permissions": permissions}
    if resume_deferred is not None:
        try:
            receipt = resume_deferred_plan(output_dir, resume_deferred, repo_path, route, dispatch)
        except GrowthProviderDeferred as error:
            typer.echo(str(error))
            raise typer.Exit(75) from None
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
            typer.echo(str(error), err=True)
            raise typer.Exit(1) from None
        typer.echo(f"Completed deferred plan {resume_deferred}. Run receipt {receipt}")
        return
    topic_list = parse_comma_separated(topics) or list(DEFAULT_TOPICS)
    token = os.getenv(token_env)
    trend_config = None
    if not repo_list:
        trend_config = GitHubTrendConfig(
            query=trend_query,
            window_days=trend_window_days,
            min_stars=trend_min_stars,
            limit=trend_limit,
            sort=trend_sort,
            order=trend_order,
            include_forks=include_forks,
        )

    for result in _scheduled_intakes(
        interval_seconds, repos=repo_list, output_dir=output_dir, state_path=state_path, memory_path=memory_path,
        promotion_history=promotion_history, event_archives=event_archive, git_mirror=git_mirror, git_ref=git_ref,
        token=token, topics=topic_list, lookback_hours=lookback_hours, max_events_per_repo=max_events_per_repo,
        trend_config=trend_config, repo_path=repo_path.resolve(), self_model_path=self_model_path,
        proposal_mode=proposal_mode, proposal_model=proposal_model or model, proposal_profile=profile,
        kernel=kernel, proposal_timeout_seconds=proposal_timeout_seconds, ignore_user_config=ignore_user_config,
    ):
        source = result.digest.get("source") or {}
        if notice := _search_notice(source):
            console.print(notice)
        elif source.get("kind") == "github_event_archive":
            console.print(f"Imported events from {len(source['files'])} archive file(s).")
        elif source.get("kind") == "git_mirror":
            console.print(_mirror_notice(source), markup=False)
        elif source:
            console.print(
                f"Trend search tracked {len(source.get('repositories') or [])} repo(s) "
                f"from query [bold]{source.get('query', '')}[/bold]"
            )
        console.print(f"Wrote {len(result.digest['items'])} item(s) to [bold green]{result.markdown_path}[/bold green]")
        console.print(f"Updated memory at [bold green]{result.memory_path}[/bold green]")
        if evolution_mode == "digest":
            continue
        base = clean_plan_base(repo_path) if evolution_mode == "codex" else None
        plan = build_self_evolution_plan(
            result.digest, repo_path=repo_path.resolve(), branch_prefix=branch_prefix, force=force_evolve,
            extra_instructions=extra_instruction, self_model_path=self_model_path,
        )
        if plan is None:
            console.print("No self-evolution plan created because no proposals matched this pass.")
            continue
        _, markdown_path = write_self_evolution_plan(output_dir, plan)
        console.print(f"Wrote self-evolution plan to [bold green]{markdown_path}[/bold green]")
        if evolution_mode == "plan":
            continue
        try:
            run_result = dispatch(plan)
        except GrowthProviderDeferred as error:
            typer.echo(str(error))
            try:
                identifier = save_deferred_plan(output_dir, plan, route, base)
                typer.echo(f"Resume this plan with --resume-deferred-plan {identifier}")
            except (OSError, ValueError, subprocess.SubprocessError) as save_error:
                typer.echo(f"Could not save a portable deferred plan. {save_error}", err=True)
            raise typer.Exit(75) from None
        console.print(
            f"{kernel.title()} kernel exited with {run_result.returncode}; last message: "
            f"[bold green]{run_result.last_message_path}[/bold green]"
        )


if __name__ == "__main__":
    app()
