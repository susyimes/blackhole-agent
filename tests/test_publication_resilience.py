import json
import subprocess
from pathlib import Path

import pytest

from blackhole_agent.capability_compounder import default_ledger_path, load_ledger
from blackhole_agent.kernel_class_closure import CLASS_CLOSURE_REQUIREMENTS
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
from blackhole_agent.mcp_http_event_stream import MCP_HTTP_EVENT_GOAL, MCP_HTTP_EVENT_ID
from blackhole_agent.publication_resilience import (
    POST_BUFFER_RETRY_BYTES,
    PROTECTED_PATH_REFUSAL_MARKER,
    PUBLICATION_FAILED,
    PUBLICATION_RESILIENCE_DONE_WHEN,
    PUBLICATION_RESILIENCE_GOAL,
    PUBLICATION_RESILIENCE_ID,
    apply_publication_failure,
    builtin_publication_resilience_proof,
    is_http_transport_abort,
    is_post_buffer_overflow,
    is_schannel_handshake_failure,
    is_terminal_publication_error,
)
from blackhole_agent.protected_paths import evaluate_protected_paths_gate
from blackhole_agent.registry_publication import merge_registry
from blackhole_agent.unbound import publish_lineage
from tests.test_unbound import init_repository


def catalog(**rows):
    entries = {key: {"id": key, "name": key, "kind": "command", "entry": "git status",
                     "proof_command": "git status", **fields} for key, fields in rows.items()}
    return json.dumps({"capabilities": entries, "schema_version": 1})


def test_registry_preserves_whole_winning_record_and_proof_timestamp():
    base = catalog(one={}, two={})
    peer = catalog(one={"updated_at": "2026-09-01T00:00:00Z"}, two={"last_proved_at": "peer"})
    mission = catalog(one={"entry": "git log", "updated_at": "2026-08-01T00:00:00Z"}, two={})
    rows = json.loads(merge_registry(base, peer, mission))["capabilities"]
    assert rows["one"] == json.loads(mission)["capabilities"]["one"]
    assert rows["two"] == json.loads(peer)["capabilities"]["two"]
    created = json.loads(merge_registry(None, catalog(first={}), catalog(second={})))
    assert set(created["capabilities"]) == {"first", "second"}


@pytest.mark.parametrize(("base", "peer", "mission", "reason"), [
    (catalog(one={}), catalog(), catalog(one={"last_proved_at": "new"}), "competing edits"),
    (catalog(), catalog(one={"extra": True}), catalog(one={"extra": 1}), "competing edits"),
    (catalog(one={}, two={}), catalog(one={"dependencies": ["two"]}, two={}),
     catalog(one={}, two={"dependencies": ["one"]}), "cycle"),
    (catalog(), '{"capabilities": {}, "capabilities": {}}', catalog(one={}), "duplicate"),
    (catalog(), catalog(one={}).replace('"schema_version": 1', '"schema_version": 2'), catalog(two={}), "format"),
], ids=["delete-edit", "json-types", "combined-cycle", "duplicate-key", "future-schema"])
def test_registry_refuses_ambiguous_or_invalid_merge(base, peer, mission, reason):
    with pytest.raises(ValueError, match=reason):
        merge_registry(base, peer, mission)


def exercise_transport_retry(tmp_path: Path, error: str) -> list[list[str]]:
    repo, receiver = tmp_path / "repo", tmp_path / "receiver.git"
    repo.mkdir()
    init_repository(repo)
    subprocess.run(["git", "init", "--bare", "-q", str(receiver)], check=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    pushes = []

    def transport(command, **kwargs):
        if "push" in command:
            pushes.append(list(command))
            if len(pushes) == 1:
                return subprocess.CompletedProcess(command, 1, "", error)
        return subprocess.run(command, **kwargs)

    receipt = publish_lineage(repo, commit, str(receiver), "main", command_runner=transport)
    head = subprocess.check_output(["git", "rev-parse", "refs/heads/main"], cwd=receiver, text=True).strip()
    assert receipt.ok and receipt.remote_after == head == commit
    assert len(pushes) == 2
    return pushes


def test_reviews_each_receiving_branch_before_any_push(tmp_path):
    writer = tmp_path / "writer"
    writer.mkdir()
    init_repository(writer)

    def git(*args, cwd=writer):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.PIPE).strip()

    base = git("rev-parse", "HEAD")
    protected = writer / "src" / "blackhole_agent" / "persona.py"
    protected.parent.mkdir()
    protected.write_text("# fixture\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "protected change")
    target = git("rev-parse", "HEAD")
    primary, secondary = tmp_path / "primary.git", tmp_path / "secondary.git"
    git("remote", "add", "both", str(primary))
    for receiver, head in ((primary, target), (secondary, base)):
        git("init", "--bare", "-q", str(receiver))
        git("push", str(receiver), f"{head}:refs/heads/main")
        git("remote", "set-url", "--add", "--push", "both", str(receiver))

    refused = publish_lineage(writer, target, "both", "main")
    assert not refused.ok and "src/blackhole_agent/persona.py" in refused.error
    assert git("rev-parse", "refs/heads/main", cwd=secondary) == base
    approved = publish_lineage(writer, target, "both", "main", operator_acknowledged=True)
    assert approved.ok and approved.remote_after == target
    assert all(git("rev-parse", "refs/heads/main", cwd=repo) == target for repo in (primary, secondary))


HANDSHAKE = "schannel: failed to receive handshake, SSL/TLS connection failed"
CLOSE_NOTIFY = "schannel: server closed abruptly (missing close_notify)"
REWIND = "error: unable to rewind rpc post data - try increasing http.postBuffer\n"
EMPTY_REPLY = "Empty reply from server"
DNS = "Could not resolve host: github.com"
CONNECT = "Failed to connect to github.com port 443 after 21097 ms: Could not connect to server"


@pytest.mark.parametrize(("error", "classifier"), [
    (HANDSHAKE, is_schannel_handshake_failure), (CLOSE_NOTIFY, is_schannel_handshake_failure),
    (REWIND + CLOSE_NOTIFY, is_post_buffer_overflow), (REWIND + "Recv failure", is_post_buffer_overflow),
    (EMPTY_REPLY, is_http_transport_abort), (DNS, is_http_transport_abort), (CONNECT, is_http_transport_abort),
    (PROTECTED_PATH_REFUSAL_MARKER, is_terminal_publication_error),
])
def test_publication_errors_have_one_retry_class(error, classifier):
    rules = (is_schannel_handshake_failure, is_post_buffer_overflow, is_http_transport_abort,
             is_terminal_publication_error)
    assert [rule for rule in rules if rule(error)] == [classifier]


@pytest.mark.parametrize("error", [REWIND + CLOSE_NOTIFY, HANDSHAKE, EMPTY_REPLY])
def test_transport_retry_preserves_ref_expectation(tmp_path, error):
    first, retry = exercise_transport_retry(tmp_path, error)
    expected = ["git", "-c", f"http.postBuffer={POST_BUFFER_RETRY_BYTES}", *first[1:]] if error.startswith(REWIND) else first
    assert retry == expected
    assert not any("http.postBuffer=" in arg for arg in first)


def test_protected_path_refusal_drops_pending_publish():
    verdict = evaluate_protected_paths_gate(("src/blackhole_agent/experience_fuel.py",), operator_acknowledged=False)
    assert verdict.blocked and not verdict.operator_acknowledged
    pending = {"pending_publish_ref": "e7b754131c475cdb13012f16f8b29f212125fd56",
               "pending_publish_mission_id": "20260817T150703Z-4f1451c3"}
    assert apply_publication_failure(pending.copy(), DNS) == {**pending, "last_publish_error": DNS}
    error = f"{verdict.reason}: {verdict.touched[0]}"
    assert error.startswith(PROTECTED_PATH_REFUSAL_MARKER)
    assert apply_publication_failure(pending, error) == {
        "pending_publish_ref": "", "pending_publish_mission_id": "", "last_publish_error": error,
    }


def test_goal_binds_publication_resilience_plane() -> None:
    assert leftover_marker_ids(PUBLICATION_RESILIENCE_GOAL) == (PUBLICATION_RESILIENCE_ID,)
    assert CLASS_CLOSURE_REQUIREMENTS[PUBLICATION_FAILED] == (PUBLICATION_RESILIENCE_ID,)
    assert PUBLICATION_RESILIENCE_ID in LOCAL_DENYLIST
    assert PUBLICATION_RESILIENCE_ID not in leftover_marker_ids(MCP_HTTP_EVENT_GOAL)
    assert leftover_marker_ids(MCP_HTTP_EVENT_GOAL) == (MCP_HTTP_EVENT_ID,)


def test_builtin_proof_refuses_diverged_remote_head() -> None:
    report = builtin_publication_resilience_proof()
    assert report["ok"] is True, report.get("checks")
    assert report["action"] == "publication_resilience"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])
    assert report["checks"]["diverged_clean_merge_publishes"]
    assert report["checks"]["diverged_clean_merge_fast_forwards"]
    assert report["checks"]["conflicting_divergence_is_refused"]
    assert report["checks"]["conflicting_remote_is_unchanged"]
    assert report["checks"]["same_sha_republication_is_idempotent"]
    assert report["checks"]["ancestor_fast_forward_publishes"]
    assert report["checks"]["terminal_mismatch_drops_pending"]
    assert report["checks"]["transient_error_keeps_pending"]
    assert report["checks"]["harvests_sticky_publish_error"]
    assert report["checks"]["proved_closer_drops_class"]
    assert report["checks"]["exhausted_catalog_rejects_ledger_only_publication"]
    assert report["checks"]["exhausted_catalog_stays_unbound_without_gate_passing_successor"]
    assert report["mission_goal"] == PUBLICATION_RESILIENCE_GOAL
    assert report["done_when"] == PUBLICATION_RESILIENCE_DONE_WHEN
    ledger = load_ledger(default_ledger_path(Path(".")))
    capability = ledger.capabilities[PUBLICATION_RESILIENCE_ID]
    assert capability.last_proof_exit_code == 0
    assert "publication" in capability.tags
    assert "git" in capability.tags
