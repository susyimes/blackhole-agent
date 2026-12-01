"""Inspect and reconcile receiving Git histories before publishing a lineage."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

from blackhole_agent.capability_compounder import (
    Capability,
    default_ledger_path,
    legacy_pipeline_was_used,
    load_ledger,
    register_capability,
    save_ledger,
    utc_now_iso,
)
from blackhole_agent.file_guard import atomic_write_json, file_guard
from blackhole_agent.protected_paths import evaluate_candidate_protected_paths
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST

SCHEMA_VERSION = 1
PUBLICATION_FAILED = "publication_failed"
PUBLICATION_RESILIENCE_ID = "capability.publication-resilience"
REPO_ROOT = Path(__file__).resolve().parents[2]
REMOTE_HEAD_MISMATCH_PREFIX = "remote-head mismatch"
STALE_PUBLICATION = "Receiving branch changed during publication"
RECEIVER_FETCH_ERROR = "Unable to fetch receiver commit"
# The August 2026 loop retried the same protected-path refusal 222 times.
PROTECTED_PATH_REFUSAL_MARKER = "protected paths require operator acknowledgment"
TERMINAL_PUBLICATION_MARKERS = (
    REMOTE_HEAD_MISMATCH_PREFIX,
    "not a fast-forward ancestor",
    "non-fast-forward",
    PROTECTED_PATH_REFUSAL_MARKER,
)

PUBLICATION_RESILIENCE_DONE_WHEN = (
    f"capability_exists:{PUBLICATION_RESILIENCE_ID};"
    f"capability_proved:{PUBLICATION_RESILIENCE_ID};"
    "no_skill_route"
)
PUBLICATION_RESILIENCE_GOAL = (
    "Repair lineage publication fail-closed on a diverged remote head: an Unbound "
    "publish whose remote branch moved to an unrelated commit still attempts the "
    "fast-forward, so a non-ancestor remote is retried until the continuous loop "
    "stalls. Refuse a remote-head mismatch before push, keep same-SHA republication "
    "idempotent, and structurally close publication_failed."
)


def publication_resilience_proof_command() -> str:
    return (
        "uv run python -c \"from blackhole_agent.publication_resilience import "
        "builtin_publication_resilience_proof; r=builtin_publication_resilience_proof(); "
        "assert r['ok'] and r.get('action')=='publication_resilience' "
        "and r.get('passed_count',0) >= 10 "
        "and not r.get('used_skill_route_discovery')\""
    )


def is_remote_head_mismatch(error: str) -> bool:
    """True for the classified diverged-remote refusal."""

    return REMOTE_HEAD_MISMATCH_PREFIX in str(error or "").lower()


def is_terminal_publication_error(error: str) -> bool:
    """Identify publication refusals that require a new review."""
    text = str(error or "").lower()
    if text.startswith(STALE_PUBLICATION.lower()):
        return True
    if text.startswith(RECEIVER_FETCH_ERROR.lower()):
        return False  # A transport diagnostic cannot establish divergent ancestry.
    return any(marker in text for marker in TERMINAL_PUBLICATION_MARKERS)


# Git requested a larger buffer after an August 2026 sideband disconnect.
POST_BUFFER_OVERFLOW_MARKER = "http.postbuffer"
POST_BUFFER_RETRY_BYTES = 524288000
# A postBuffer rewind can also report that the server closed abruptly.
_SCHANNEL_HANDSHAKE_MARKERS = (
    "failed to receive handshake",
    "server closed abruptly",
    "missing close_notify",
)


def is_post_buffer_overflow(error: str) -> bool:
    """True when git itself asked the push to increase http.postBuffer."""

    return POST_BUFFER_OVERFLOW_MARKER in str(error or "").lower()


def is_schannel_handshake_failure(error: str) -> bool:
    """True for a harvested schannel TLS abort that did not ask for a larger buffer."""

    text = str(error or "").lower()
    if POST_BUFFER_OVERFLOW_MARKER in text or "schannel:" not in text:
        return False
    return any(marker in text for marker in _SCHANNEL_HANDSHAKE_MARKERS)


# Observed in the August DNS and connect failures and the October empty reply.
_HTTP_TRANSPORT_ABORT_MARKERS = (
    "empty reply from server",
    "could not connect to",
    "could not resolve host",
)


def is_http_transport_abort(error: str) -> bool:
    """Identify HTTP abortions eligible for a retry with the same settings."""
    text = str(error or "").lower()
    if POST_BUFFER_OVERFLOW_MARKER in text or "schannel:" in text:
        return False
    return any(marker in text for marker in _HTTP_TRANSPORT_ABORT_MARKERS)


@dataclass(frozen=True)
class PublicationResult:
    """Result of publishing one proven lineage commit to a remote branch."""

    ok: bool
    commit_sha: str
    remote: str
    branch: str
    remote_before: str
    remote_after: str
    error: str
    command: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PublicationReceiver:
    target: str
    read_url: str | None  # None reads through the named remote and its upload-pack settings.
    push_env: dict[str, str] | None = None


@dataclass(frozen=True)
class PublicationReview:
    """The authorized ref update and the verified prefix of its deliveries."""

    source: str
    tip: str
    receivers: tuple[str, ...]
    before: tuple[str, ...]
    delivered: int = 0
    pin_id: str = ""

    @classmethod
    def load(cls, path: Path) -> PublicationReview | None:
        try:
            saved = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        review = cls(saved["source"], saved["tip"], tuple(saved["receivers"]), tuple(saved["before"]),
                     saved["delivered"], saved.get("pin_id", ""))
        oids = [review.source, review.tip, *(head for head in review.before if head != "")]
        if (len(review.receivers) != len(review.before) or type(review.delivered) is not int
                or not 0 <= review.delivered <= len(review.before)
                or not re.fullmatch(r"(?:[0-9a-f]{64})?", review.pin_id)
                or any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) for oid in oids)):
            raise ValueError("Invalid publication review")
        return review

    def save(self, path: Path) -> None:
        atomic_write_json(path, asdict(self))

    def update_pin(self, repo: Path, command_runner: Callable[..., Any], *, delete: bool = False) -> None:
        """Keep this review's commit graph alive until every receiving branch is verified."""
        from blackhole_agent.unbound import run_command

        ref = f"refs/blackhole-agent/publications/{self.pin_id}"
        if delete:
            # A finished review may be replayed after its local pin was released.
            exists = run_command(["git", "show-ref", "--verify", "--quiet", ref], cwd=repo,
                                 command_runner=command_runner, check=False)
            if exists.returncode == 1:
                return
        update = ["-d", ref, self.tip] if delete else [ref, self.tip]
        run_command(["git", "update-ref", "--no-deref", *update], cwd=repo, command_runner=command_runner)

    def recover_tip(self, repo: Path, remote: str, branch: str, receivers: list[PublicationReceiver],
                    heads: tuple[str, ...], command_runner: Callable[..., Any]) -> str:
        """An older receipt or replacement clone can recover the exact merge from a receiving branch."""
        from blackhole_agent.unbound import git_commit_exists

        if git_commit_exists(repo, self.tip, command_runner=command_runner):
            return ""
        for receiver, head in zip(receivers, heads):
            if not head:
                continue
            error = acquire_receiver_head(repo, remote, branch, head, receiver.read_url, command_runner)
            if error:
                return error
            if git_commit_exists(repo, self.tip, command_runner=command_runner):
                return ""
        return f"{STALE_PUBLICATION}: saved release tip {self.tip} is unavailable"

    @staticmethod
    def path_for(mission_state: Path, remote: str, branch: str) -> Path:
        destination = sha256(f"{remote}\0{branch}".encode()).hexdigest()
        return mission_state.with_name(f"publication-{destination}.json")

    @staticmethod
    def identify(receivers: list[PublicationReceiver]) -> tuple[str, ...]:
        return tuple(sha256(receiver.target.encode()).hexdigest() for receiver in receivers)


def _bind_url(url: str, *, push_remote: str = "") -> tuple[str, dict[str, str]]:
    """Address an expanded URL verbatim. Bind a fan-out write to one URL of the named remote."""
    alias = f"blackhole-receiver-{uuid.uuid4().hex}:"
    settings = [(f"url.{url}.insteadOf", alias)]
    if push_remote:
        key = f"remote.{push_remote}.pushurl"
        settings.extend(((key, ""), (key, alias)))
    env = os.environ.copy()
    index = int(env.get("GIT_CONFIG_COUNT") or 0)
    for key, value in settings:
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
        index += 1
    env["GIT_CONFIG_COUNT"] = str(index)
    return alias, env


def publication_receivers(repo: Path, remote: str, command_runner: Callable[..., Any]) -> list[PublicationReceiver]:
    """Resolve and preflight all write destinations before sending to the first one."""
    from blackhole_agent.unbound import run_command

    def config(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return run_command(["git", *args], cwd=repo, command_runner=command_runner, check=False, env=env)

    push_urls = ("remote", "get-url", "--push", "--all", "--", remote)
    push = config(*push_urls)
    if push.returncode == 2:  # A literal repository argument, outside the named remotes.
        rules = config("config", "--null", "--get-regexp", r"^url\..*\.pushinsteadof$")
        if rules.returncode not in (0, 1):
            raise RuntimeError(rules.stderr.strip() or "Unable to read Git push URL rewrites")
        matches = []
        for rule in rules.stdout.split("\0"):
            key, sep, prefix = rule.partition("\n")
            if sep and remote.startswith(prefix):
                matches.append((prefix, key[4:-len(".pushinsteadof")]))
        if not matches:
            return [PublicationReceiver(remote, None)]
        prefix, base = max(matches, key=lambda pair: len(pair[0]))
        url = base + remote[len(prefix):]
        return [PublicationReceiver(url, url)]
    if push.returncode or not push.stdout.splitlines():
        raise RuntimeError(push.stderr.strip() or "Unable to resolve Git push destinations")
    fetch = config("remote", "get-url", "--", remote)
    if fetch.returncode:
        raise RuntimeError(fetch.stderr.strip() or "Unable to resolve Git fetch URL")
    # Keep remote-specific upload-pack settings when the read and write URLs agree.
    fetch_url = fetch.stdout.rstrip("\r\n")
    urls = push.stdout.splitlines()
    receivers = []
    for url in dict.fromkeys(urls):
        env = None
        if len(urls) > 1:
            _, env = _bind_url(url, push_remote=remote)
            selected = config(*push_urls, env=env)
            if selected.returncode or selected.stdout.splitlines() != [url]:
                raise RuntimeError("Git could not isolate a single publication destination")
        receivers.append(PublicationReceiver(url, None if url == fetch_url else url, env))
    return receivers


def publication_read_targets(repo: Path, remote: str, command_runner: Callable[..., Any]) -> tuple[str | None, ...]:
    """Read addresses for controllers still running across a checkout update."""
    return tuple(receiver.read_url for receiver in publication_receivers(repo, remote, command_runner))


def read_publication_receiver(
    repo: Path, remote: str, push_url: str | None, args: list[str], ref: str, command_runner: Callable[..., Any],
) -> subprocess.CompletedProcess:
    """Run ls-remote or fetch against the same endpoint that will receive the push."""
    from blackhole_agent.unbound import run_command

    env = None
    if push_url is not None:
        remote, env = _bind_url(push_url)
    return run_command(["git", *args, "--", remote, ref], cwd=repo, env=env, command_runner=command_runner, check=False)


def acquire_receiver_head(
    repo: Path, remote: str, branch: str, head: str, push_url: str | None, command_runner: Callable[..., Any],
) -> str:
    """Obtain a missing advertised commit without changing local refs, index or FETCH_HEAD."""
    from blackhole_agent.unbound import git_commit_exists, remote_branch_head

    if not head or git_commit_exists(repo, head, command_runner=command_runner):
        return ""
    failure = f"{RECEIVER_FETCH_ERROR} {head}"
    try:
        fetched = read_publication_receiver(
            repo, remote, push_url,
            ["fetch", "--no-tags", "--no-prune", "--no-prune-tags", "--no-recurse-submodules",
             "--no-write-fetch-head", "--no-auto-maintenance", "--refmap="],
            head, command_runner,
        )
        if fetched.returncode or not git_commit_exists(repo, head, command_runner=command_runner):
            return f"{failure}: {(fetched.stderr or fetched.stdout or '').strip() or 'commit unavailable'}"
        current, error = remote_branch_head(repo, remote, branch, push_url=push_url, command_runner=command_runner)
    except subprocess.TimeoutExpired as exc:
        return f"{failure}: timed out after {exc.timeout}s"
    except OSError as exc:
        return f"{failure}: {exc}"
    if error:
        return f"{failure}: {error}"
    if current != head:
        return f"Receiving branch changed during fetch: expected {head}, observed {current or '(missing)'}"
    return ""


def receiver_contains_release(
    repo: Path, remote: str, branch: str, receiver: PublicationReceiver, head: str, tip: str,
    command_runner: Callable[..., Any],
) -> tuple[bool, str]:
    """Verify the reviewed commit against the actual receiving history."""
    from blackhole_agent.unbound import remote_head_is_fast_forward

    if not head or head == tip:
        return head == tip, ""
    error = acquire_receiver_head(repo, remote, branch, head, receiver.read_url, command_runner)
    return not error and remote_head_is_fast_forward(repo, tip, head, command_runner=command_runner), error


def deliver_reviewed_ref(
    repo: Path, remote: str, branch: str, receiver: PublicationReceiver, expected: str, tip: str,
    command_runner: Callable[..., Any],
) -> tuple[tuple[str, ...], str, str]:
    """Deliver a prechecked fast-forward. Every retry carries the original receiver expectation."""
    from blackhole_agent.unbound import remote_branch_head, run_command

    ref = f"refs/heads/{branch}"
    command = ("git", "push", f"--force-with-lease={ref}:{expected}", "--", remote, f"{tip}:{ref}")
    retried = False
    while True:
        try:
            pushed = run_command(
                list(command), cwd=repo, env=receiver.push_env, command_runner=command_runner, timeout=300, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            error, retryable = f"git push timed out after {exc.timeout}s", True
        else:
            error = ""
            if pushed.returncode:
                error = (pushed.stderr or pushed.stdout or "").strip() or f"git push exited {pushed.returncode}"
            retryable = (
                is_http_transport_abort(error) or is_schannel_handshake_failure(error) or is_post_buffer_overflow(error)
                # Match Git's status for this ref. Hook stderr alone can contain the same diagnostic.
                or re.search(
                    rf"(?m)^[ \t]*! \[remote rejected\][^\r\n]* -> {re.escape(branch)}"
                    r" \(fatal error in commit_refs_rules[ \t]*(?:\r?\n[ \t]*)?\)[ \t]*\r?$", error,
                ) is not None
            )
        observed, read_error = remote_branch_head(
            repo, remote, branch, push_url=receiver.read_url, command_runner=command_runner,
        )
        if read_error:
            return command, "", f"{error}. Unable to verify publication: {read_error}" if error else read_error
        if observed == tip:
            return command, tip, ""
        current = observed or "(missing)"
        if observed != expected:
            delivered, read_error = receiver_contains_release(repo, remote, branch, receiver, observed, tip, command_runner)
            if delivered or read_error:
                return command, observed, read_error
            return command, observed, f"{STALE_PUBLICATION}: expected {expected or '(missing)'}, observed {current}"
        if not retryable or retried:
            return command, observed, error or f"Remote verification mismatch: expected {tip}, observed {current}"
        if is_post_buffer_overflow(error):
            command = ("git", "-c", f"http.postBuffer={POST_BUFFER_RETRY_BYTES}", *command[1:])
        retried = True


def publish_lineage(
    repo_path: Path,
    commit_sha: str,
    remote: str,
    branch: str,
    *,
    command_runner: Callable[..., Any] = subprocess.run,
    operator_acknowledged: bool = False,
    review_path: Path | None = None,
) -> PublicationResult:
    """Serialize ownership of a durable review through delivery and release of its Git ref."""
    if review_path is not None:
        review_path.parent.mkdir(parents=True, exist_ok=True)
    with file_guard(review_path) if review_path is not None else nullcontext():
        return _publish_lineage(repo_path, commit_sha, remote, branch, command_runner, operator_acknowledged, review_path)


def _publish_lineage(repo_path: Path, commit_sha: str, remote: str, branch: str, command_runner: Callable[..., Any],
                     operator_acknowledged: bool, review_path: Path | None) -> PublicationResult:
    from blackhole_agent.unbound import remote_branch_head, remote_head_is_fast_forward, run_command

    remote_before = ""
    command: tuple[str, ...] = ()

    def receipt(error: str = "", after: str = "") -> PublicationResult:
        return PublicationResult(
            ok=not error, commit_sha=commit_sha, remote=remote, branch=branch,
            remote_before=remote_before, remote_after=after, error=error, command=command,
        )

    try:
        review = PublicationReview.load(review_path) if review_path is not None else None
    except (ValueError, TypeError, KeyError):
        return receipt(f"{STALE_PUBLICATION}: invalid saved receiver review")
    if review:
        commit_sha = review.source
    else:
        revision = run_command(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{commit_sha.strip()}^{{commit}}"],
            cwd=repo_path, command_runner=command_runner, check=False,
        )
        if not commit_sha.strip() or revision.returncode:
            return receipt(f"Lineage commit does not exist: {commit_sha}")
        commit_sha = revision.stdout.strip()
    try:
        receivers = publication_receivers(repo_path, remote, command_runner)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return receipt(str(exc) or "Unable to resolve Git push destinations")

    receiver_ids = PublicationReview.identify(receivers) if review_path is not None else ()
    if review and review.receivers != receiver_ids:
        return receipt(f"{STALE_PUBLICATION}: saved receiver set changed")

    def read_heads() -> tuple[tuple[str, ...], str]:
        heads = []
        for receiver in receivers:
            head, error = remote_branch_head(
                repo_path, remote, branch, command_runner=command_runner, push_url=receiver.read_url,
            )
            if error:
                return (), error
            heads.append(head)
        return tuple(heads), ""

    current, error = read_heads()
    if error:
        return receipt(error)
    before = review.before if review else current
    remote_before = before[0]
    publish_sha = review.tip if review else commit_sha

    def fast_forward(head: str, tip: str) -> bool:
        return remote_head_is_fast_forward(repo_path, head, tip, command_runner=command_runner)

    if review:
        error = review.recover_tip(repo_path, remote, branch, receivers, current, command_runner)
        if error:
            return receipt(error)
        if not fast_forward(commit_sha, publish_sha):
            return receipt(f"{STALE_PUBLICATION}: saved release tip no longer descends from {commit_sha}")

    def contains_release(index: int, head: str) -> tuple[bool, str]:
        return receiver_contains_release(repo_path, remote, branch, receivers[index], head, publish_sha, command_runner)

    pending = set()
    for index, (head, approved) in enumerate(zip(current, before)):
        if head == publish_sha:
            continue
        expected = publish_sha if review and index < review.delivered else approved
        if review is None or head != expected:
            delivered, error = contains_release(index, head)
            if error:
                return receipt(error)
            if delivered:
                continue
        if head != expected:
            return receipt(f"{STALE_PUBLICATION}: destination {index + 1} expected "
                           f"{expected or '(missing)'}, observed {head or '(missing)'}")
        pending.add(index)
    if review is None and any(not fast_forward(current[index], publish_sha) for index in pending):
        # Once reconciliation is needed, include every head in the same reviewed tip.
        for head in dict.fromkeys(current):
            if fast_forward(head, publish_sha):
                continue
            if fast_forward(publish_sha, head):
                publish_sha = head
                continue
            try:
                merged = integrate_clean_divergence(repo_path, head, publish_sha, command_runner=command_runner)
            except ValueError as exc:
                return receipt(f"{REMOTE_HEAD_MISMATCH_PREFIX}: capabilities/ledger.json: {exc}")
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                return receipt(f"Unable to integrate receiving history: {exc}")
            if not merged:
                return receipt(f"{REMOTE_HEAD_MISMATCH_PREFIX}: {head} is not a fast-forward ancestor of {publish_sha}")
            publish_sha = merged
        pending = {index for index, head in enumerate(current) if head != publish_sha}
    for head in dict.fromkeys(before[index] for index in sorted(pending)):
        if not fast_forward(head, publish_sha):
            return receipt(f"{REMOTE_HEAD_MISMATCH_PREFIX}: {head} is not a fast-forward ancestor of {publish_sha}")
        if head:
            protected = evaluate_candidate_protected_paths(
                target_repo_path=repo_path, candidate_repo_path=repo_path,
                target_before=head, candidate_head=publish_sha,
                operator_acknowledged=operator_acknowledged, command_runner=command_runner,
            )
            if protected.blocked:
                detail = f": {', '.join(protected.touched)}" if protected.touched else ""
                return receipt(protected.reason + detail)

    if review_path is not None and pending:
        review = review or PublicationReview(commit_sha, publish_sha, receiver_ids, before)
        needs_save = not review.pin_id
        if needs_save:
            # Stable across a crash before the first save. The receipt carries the ID if it is moved.
            review = replace(review, pin_id=sha256(os.fsencode(os.path.normcase(review_path.resolve()))).hexdigest())
        try:
            review.update_pin(repo_path, command_runner)
            if needs_save:
                review.save(review_path)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return receipt(f"Unable to retain reviewed release: {exc}")
    primary = current[0]
    for index, (receiver, approved) in enumerate(zip(receivers, before)):
        if index in pending:
            command, observed, error = deliver_reviewed_ref(
                repo_path, remote, branch, receiver, approved, publish_sha, command_runner,
            )
            if error:
                if len(receivers) > 1:
                    return receipt(f"{error} (destination {index + 1} of {len(receivers)})")
                return receipt(error, observed)
            if index == 0:
                primary = observed
        if review is not None and index >= review.delivered:
            review = replace(review, delivered=index + 1)
            review.save(review_path)
    if len(receivers) > 1:
        after, error = read_heads()
        if error:
            return receipt(error)
        for index, head in enumerate(after):
            delivered, error = contains_release(index, head)
            if not delivered:
                return receipt(error or f"{STALE_PUBLICATION}: destination {index + 1} lacks {publish_sha}, "
                               f"observed {head or '(missing)'}")
        primary = after[0]
    if review is not None and review.pin_id:
        try:
            review.update_pin(repo_path, command_runner, delete=True)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return receipt(f"Unable to release publication pin: {exc}", after=primary)
    return receipt(after=primary)


def apply_publication_failure(loop_state: dict[str, Any], error: str) -> dict[str, Any]:
    """Record a failed publish; a terminal refusal must not retry forever."""

    payload = loop_state if isinstance(loop_state, dict) else {}
    payload["last_publish_error"] = str(error or "")
    if is_terminal_publication_error(error):
        payload["pending_publish_ref"] = ""
        payload["pending_publish_mission_id"] = ""
    return payload


def harvest_publication_event(loop_state: dict[str, Any]) -> dict[str, str] | None:
    """Shape a sticky continuous-loop publish error as experience fuel."""

    error = str((loop_state or {}).get("last_publish_error") or "").strip()
    if not error:
        return None
    return {
        "class_id": PUBLICATION_FAILED,
        "source": "unbound",
        "summary": "continuous loop publication failed",
        "evidence": error[:400],
    }


def ensure_publication_resilience_capability(*, repo_path: Path | None = None) -> Capability:
    """Register the closer on the live ledger once the proof is green."""

    root = (repo_path or REPO_ROOT).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=PUBLICATION_RESILIENCE_ID,
        name="Lineage publication fail-closed on remote-head mismatch",
        description=(
            "Unbound publication refuses a remote branch whose head is not a "
            "fast-forward ancestor before git push, keeps same-SHA republication "
            "idempotent, and drops hopeless pending publishes so the continuous "
            "loop cannot stall on publication_failed. Harvest drops the class "
            "once this closer is proved."
        ),
        kind="python",
        entry="blackhole_agent.publication_resilience:builtin_publication_resilience_proof",
        proof_command=publication_resilience_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "unbound.milestone-gate",
        ),
        behavior_paths=(
            "src/blackhole_agent/publication_resilience.py",
            "src/blackhole_agent/unbound.py",
            "src/blackhole_agent/kernel_class_closure.py",
            "src/blackhole_agent/kernel_leftover.py",
            "src/blackhole_agent/kernel_genesis_diversify.py",
            "src/blackhole_agent/local_capability_kernel.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "A diverged remote head is refused before push as a classified "
            "remote-head mismatch; same-SHA republication stays idempotent, "
            "the continuous loop does not retry a hopeless SHA, and "
            "publication_failed closes once this closer is proved."
        ),
        tags=("publication", "git", "lineage", "fast-forward", "experience-fuel"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
        source_mission_id="20260830T042154Z-dbce9e58",
        source_milestone=1,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def integrate_clean_divergence(
    repo_path: Path,
    remote_head: str,
    lineage_tip: str,
    *,
    command_runner: Callable[..., Any] = subprocess.run,
) -> str:
    """Write a two-parent merge object without touching the publisher's checkout."""
    from blackhole_agent.registry_publication import publication_tree
    from blackhole_agent.unbound import run_command

    def git(*args: str, **options: Any) -> subprocess.CompletedProcess:
        return run_command(["git", *args], cwd=repo_path, command_runner=command_runner, **options)

    if not remote_head or not lineage_tip:
        return ""
    tree = publication_tree(git, remote_head, lineage_tip)
    if not tree:
        return ""
    return git(
        "commit-tree", tree, "-p", remote_head, "-p", lineage_tip,
        "-m", "Integrate a clean remote sibling with the proved lineage",
    ).stdout.strip()


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", *arguments], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def _commit_file(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text + "\n", encoding="utf-8")
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-qm", text)
    return _git(repo, "rev-parse", "HEAD")


def builtin_publication_resilience_proof() -> dict[str, Any]:
    """Exercise publication, refusal and retry against independent local Git repositories."""

    from blackhole_agent.experience_fuel import harvest_experience
    from blackhole_agent.kernel_class_closure import class_is_closed
    from blackhole_agent.kernel_genesis_bind import _register_proved as register_catalog_proved
    from blackhole_agent.kernel_genesis_diversify import (
        DIVERSITY_CATALOG,
        _prepare_exhausted_catalog,
        bind_gate_passing_successor,
    )
    from blackhole_agent.unbound import remote_head_is_fast_forward

    pending = {"pending_publish_ref": "abc", "pending_publish_mission_id": "m1"}
    mismatch = f"{REMOTE_HEAD_MISMATCH_PREFIX}: abc is not a fast-forward ancestor of def"
    transient = "simulated remote failure"
    checks = {
        "denylists_self": PUBLICATION_RESILIENCE_ID in LOCAL_DENYLIST,
        "leftover_marker": leftover_marker_ids(PUBLICATION_RESILIENCE_GOAL) == (PUBLICATION_RESILIENCE_ID,),
        "detects_classified_mismatch": is_remote_head_mismatch(mismatch),
        "detects_git_non_fast_forward": is_terminal_publication_error("! [rejected] sha -> main (non-fast-forward)"),
        "ignores_transient_transport": not is_terminal_publication_error(transient),
        "terminal_mismatch_drops_pending": apply_publication_failure(pending.copy(), mismatch) == {
            "pending_publish_ref": "", "pending_publish_mission_id": "", "last_publish_error": mismatch,
        },
        "transient_error_keeps_pending": apply_publication_failure(pending.copy(), transient) == {
            **pending, "last_publish_error": transient,
        },
    }

    with tempfile.TemporaryDirectory(prefix="publication-peers-") as tmp:
        root = Path(tmp)
        repo, remote, peer = (root / name for name in ("repo", "remote.git", "peer"))
        _git(root, "init", "-qb", "main", str(repo))
        _git(repo, "config", "user.email", "pub@test.local")
        _git(repo, "config", "user.name", "Pub Test")
        seed = _commit_file(repo, "README.md", "seed")
        _git(root, "init", "--bare", str(remote))
        _git(repo, "remote", "add", "origin", remote.as_posix())
        pushes: list[list[str]] = []

        def record(command, **kwargs):
            if "push" in command:
                pushes.append(command)
            return subprocess.run(command, **kwargs)

        created = publish_lineage(repo, seed, remote.as_posix(), "main")
        checks["empty_remote_creates_branch"] = (
            created.ok and created.remote_before == "" and created.remote_after == seed
        )
        tip = _commit_file(repo, "advance.txt", "next")
        published = publish_lineage(repo, tip, "origin", "main", command_runner=record)
        checks["ancestor_fast_forward_publishes"] = (
            published.ok
            and published.remote_before == seed
            and published.remote_after == tip
            and remote_head_is_fast_forward(repo, seed, tip)
            and bool(pushes)
        )
        pushes.clear()
        republished = publish_lineage(repo, tip, "origin", "main", command_runner=record)
        checks["same_sha_republication_is_idempotent"] = (
            republished.ok and republished.remote_before == republished.remote_after == tip and not pushes
        )
        checks["remote_head_matches_tip"] = _git(remote, "rev-parse", "main") == tip

        _git(
            root, "clone", "--no-local", "-b", "main", "-c", "user.name=Peer", "-c", "user.email=peer@test.local",
            remote.as_posix(), str(peer),
        )
        remote_tip = _commit_file(peer, "remote-only.txt", "remote")
        _git(peer, "push", "origin", "main")
        local_tip = _commit_file(repo, "local.txt", "local")
        pushes.clear()
        integrated = publish_lineage(repo, local_tip, "origin", "main", command_runner=record)
        merged = integrated.remote_after
        checks["diverged_clean_merge_publishes"] = (
            integrated.ok
            and integrated.remote_before == remote_tip
            and _git(remote, "show", "-s", "--format=%P", merged).split() == [remote_tip, local_tip]
            and _git(remote, "show", f"{merged}:remote-only.txt") == "remote"
            and _git(remote, "show", f"{merged}:local.txt") == "local"
            and bool(pushes)
            and not any("--force" in item or "--force-with-lease" in item for item in pushes)
        )
        checks["diverged_clean_merge_fast_forwards"] = (
            _git(remote, "rev-parse", "main") == merged and remote_head_is_fast_forward(repo, remote_tip, merged)
        )
        checks["unknown_remote_sha_is_not_ancestor"] = (
            remote_head_is_fast_forward(repo, remote_tip, local_tip) is False
            and remote_head_is_fast_forward(repo, "0" * 40, local_tip) is False
        )

        remote_tip = _commit_file(peer, "shared.txt", "remote")
        _git(peer, "push", "origin", "HEAD:refs/heads/conflict")
        local_tip = _commit_file(repo, "shared.txt", "local")
        pushes.clear()
        refused = publish_lineage(repo, local_tip, "origin", "conflict", command_runner=record)
        checks["conflicting_divergence_is_refused"] = (
            not refused.ok and is_remote_head_mismatch(refused.error)
            and refused.remote_before == remote_tip and not pushes
        )
        checks["conflicting_remote_is_unchanged"] = _git(remote, "rev-parse", "conflict") == remote_tip

    with tempfile.TemporaryDirectory(prefix="publication-harvest-") as tmp:
        root = Path(tmp)
        loop_dir = root / ".blackhole-agent" / "unbound"
        loop_dir.mkdir(parents=True)
        loop_state = {"last_publish_error": mismatch}
        (loop_dir / "continuous-loop.json").write_text(json.dumps(loop_state) + "\n", encoding="utf-8")
        event = harvest_publication_event(loop_state)
        fuel = harvest_experience(root, limit=5)
        checks["harvests_sticky_publish_error"] = (
            event is not None
            and event["class_id"] == PUBLICATION_FAILED
            and any(item.class_id == PUBLICATION_FAILED for item in fuel.candidates)
        )
        register_catalog_proved(root, PUBLICATION_RESILIENCE_ID)
        closed_fuel = harvest_experience(root, limit=5)
        checks["proved_closer_drops_class"] = class_is_closed(
            PUBLICATION_FAILED, root
        ) is True and not any(
            item.class_id == PUBLICATION_FAILED for item in closed_fuel.candidates
        )
        checks["empty_loop_is_not_harvested"] = harvest_publication_event({}) is None

    catalog = DIVERSITY_CATALOG
    checks["catalog_names_publication"] = (
        len(catalog) > 8
        and catalog[8]["id"] == PUBLICATION_RESILIENCE_ID
        and catalog[7]["id"] == "capability.mcp-http-event-stream"
    )
    with tempfile.TemporaryDirectory(prefix="publication-bind-") as tmp:
        root = Path(tmp)
        _prepare_exhausted_catalog(root)
        for item in catalog:
            if item["id"] != PUBLICATION_RESILIENCE_ID:
                register_catalog_proved(root, item["id"])
        from blackhole_agent.mission_selection import assess_mission_selection

        gate = assess_mission_selection(root, PUBLICATION_RESILIENCE_GOAL, PUBLICATION_RESILIENCE_DONE_WHEN, history=[])
        live_goal, live_done, live_source = bind_gate_passing_successor(root)
    checks["exhausted_catalog_rejects_ledger_only_publication"] = (
        not gate.accepted
        and live_goal != PUBLICATION_RESILIENCE_GOAL
        and PUBLICATION_RESILIENCE_ID not in live_done
        and live_source != "genesis_bind_publication"
    )
    checks["exhausted_catalog_stays_unbound_without_gate_passing_successor"] = (
        (live_goal, live_done, live_source) == ("", "", "")
    )
    checks["schema_version"] = SCHEMA_VERSION == 1
    checks["no_skill_route"] = not legacy_pipeline_was_used()

    ok = all(checks.values())
    if ok:
        ensure_publication_resilience_capability()
    return {
        "ok": ok,
        "action": "publication_resilience",
        "checks": checks,
        "passed_count": sum(1 for value in checks.values() if value),
        "check_count": len(checks),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
        "mission_goal": PUBLICATION_RESILIENCE_GOAL,
        "done_when": PUBLICATION_RESILIENCE_DONE_WHEN,
    }
