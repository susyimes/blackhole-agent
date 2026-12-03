"""Failure-window checks for durable invocation admission."""

import json
import sqlite3
from contextlib import closing

import pytest

from blackhole_agent.invocation_receipts import (
    InvocationReceipts,
    ReceiptError,
    mcp_call_digest,
    request_digest,
    solve_request_digest,
)
from blackhole_agent.process_capture import ProcessCancelled


def test_canonical_request_and_restart_replay(tmp_path):
    effects = []

    def operation():
        effects.append("written")
        return 200, {"output": len(effects)}

    first = InvocationReceipts(tmp_path).execute("work", "cap", {"a": 1, "b": {"c": 2}}, operation)
    restarted = InvocationReceipts(tmp_path)
    repeated = restarted.execute("work", "cap", {"b": {"c": 2}, "a": 1}, operation)
    assert first == (200, {"output": 1}, False)
    assert repeated == (200, {"output": 1}, True)
    assert restarted.lookup("work")["response"] == first[1]
    for capability, value in [("other", {"a": 1, "b": {"c": 2}}), ("cap", {"a": 3})]:
        with pytest.raises(ReceiptError) as caught:
            restarted.execute("work", capability, value, operation)
        assert caught.value.payload["code"] == "idempotency_conflict"
    assert effects == ["written"]


@pytest.mark.parametrize("key", ["", "../work", "work/key", "a" * 129, "a b", "中文", "key\n", None])
def test_invalid_keys_never_execute(tmp_path, key):
    effects = []
    with pytest.raises(ReceiptError) as caught:
        InvocationReceipts(tmp_path).execute(key, "cap", {}, lambda: effects.append("written"))
    assert caught.value.status == 400
    assert not effects


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_input_never_reserves_or_executes(tmp_path, value):
    receipts = InvocationReceipts(tmp_path)
    effects = []
    with pytest.raises(ReceiptError) as caught:
        receipts.execute("work", "cap", {"n": value}, lambda: effects.append("written"))
    assert caught.value.status == 400
    with pytest.raises(ReceiptError) as missing:
        receipts.lookup("work")
    assert missing.value.status == 404
    assert not effects


def test_unwritable_store_never_executes(tmp_path):
    (tmp_path / ".blackhole-agent").write_text("not a directory")
    effects = []
    with pytest.raises(ReceiptError) as caught:
        InvocationReceipts(tmp_path).execute("work", "cap", {}, lambda: effects.append("written"))
    assert caught.value.status == 503
    assert not effects


def test_unexpected_failure_after_effect_remains_unknown(tmp_path):
    effects = []

    def operation():
        effects.append("written")
        raise RuntimeError("lost result after external side effect")

    receipts = InvocationReceipts(tmp_path)
    with pytest.raises(ReceiptError) as caught:
        receipts.execute("work", "cap", {}, operation)
    assert caught.value.status == 500
    assert receipts.lookup("work")["state"] == "outcome_unknown"
    with pytest.raises(ReceiptError) as replay:
        InvocationReceipts(tmp_path).execute("work", "cap", {}, operation)
    assert replay.value.status == 409
    assert replay.value.payload["code"] == "outcome_unknown"
    assert effects == ["written"]


@pytest.mark.parametrize("damage", ["unwritable", "truncated", "wrong_attempt", "wrong_digest"])
def test_lost_or_unrelated_result_cannot_complete_a_reservation(tmp_path, monkeypatch, damage):
    receipts = InvocationReceipts(tmp_path)
    effects = []

    def full_disk(*args):
        raise OSError("injected full disk")

    def operation():
        effects.append("written")
        with closing(sqlite3.connect(receipts.path)) as db:
            db.execute("CREATE TRIGGER unavailable BEFORE UPDATE ON receipts BEGIN SELECT RAISE(ABORT, 'full'); END")
        return 200, {"saved": True}

    if damage == "unwritable":
        monkeypatch.setattr("blackhole_agent.invocation_receipts.atomic_write_text", full_disk)
    with pytest.raises(ReceiptError) as caught:
        receipts.execute("work", "cap", {}, operation)
    assert caught.value.status == 503
    with closing(sqlite3.connect(receipts.path)) as db:
        db.execute("DROP TRIGGER unavailable")
    if damage != "unwritable":
        journal, = receipts.path.parent.glob("invocation-result-*.json")
        record = json.loads(journal.read_bytes())
        record[0 if damage == "wrong_attempt" else 1] = "unrelated"
        journal.write_text("[" if damage == "truncated" else json.dumps(record), encoding="utf-8")
    restarted = InvocationReceipts(tmp_path)
    assert restarted.lookup("work")["state"] == "outcome_unknown"
    with pytest.raises(ReceiptError) as replay:
        restarted.execute("work", "cap", {}, operation)
    assert replay.value.status == 409
    assert effects == ["written"]


@pytest.mark.parametrize("lookup_first", [True, False])
def test_failed_admission_cleanup_releases_only_the_refused_attempt(tmp_path, lookup_first):
    receipts = InvocationReceipts(tmp_path)

    def at_capacity():
        with closing(sqlite3.connect(receipts.path)) as db:
            db.execute("CREATE TRIGGER unavailable BEFORE DELETE ON receipts BEGIN SELECT RAISE(ABORT, 'full'); END")
        return 429, {"retry_after": 1}

    with pytest.raises(ReceiptError, match="storage unavailable"):
        receipts.execute("job", "cap", {}, at_capacity)
    with closing(sqlite3.connect(receipts.path)) as db:
        db.execute("DROP TRIGGER unavailable")
    if lookup_first:
        with pytest.raises(ReceiptError) as missing:
            receipts.lookup("job")
        assert missing.value.status == 404
    assert receipts.execute("job", "different", {}, lambda: (200, {"new": True})) == (200, {"new": True}, False)
    assert receipts.lookup("job")["response"] == {"new": True}
    assert not list(receipts.path.parent.glob("invocation-result-*.json"))


def test_existing_receipt_database_keeps_completed_and_unknown_results(tmp_path):
    receipts = InvocationReceipts(tmp_path)
    receipts.path.parent.mkdir()
    with closing(sqlite3.connect(receipts.path)) as db:
        db.execute("CREATE TABLE receipts (key TEXT PRIMARY KEY, request_digest TEXT, status_code INTEGER, response TEXT)")
        db.executemany("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                       [("finished", "past", 502, '{"error":"after append"}'), ("interrupted", "past", None, None)])
        db.commit()
    assert receipts.execute_digest("finished", "past", pytest.fail) == (502, {"error": "after append"}, True)
    assert receipts.lookup("interrupted")["state"] == "outcome_unknown"
    with pytest.raises(ReceiptError) as unknown:
        receipts.execute_digest("interrupted", "past", pytest.fail)
    assert unknown.value.payload["code"] == "outcome_unknown"
    with pytest.raises(ReceiptError, match="different attempt"):
        receipts.reconcile("interrupted", {"attempt_id": "0" * 32, "request_digest": "past",
                                           "outcome": "no_effect", "evidence": "external reversal"})


@pytest.mark.parametrize("outage", [False, True])
def test_authorized_retry_keeps_identity_across_capacity_refusal(tmp_path, outage):
    receipts = InvocationReceipts(tmp_path)

    def interrupt():
        raise ProcessCancelled()

    with pytest.raises(ProcessCancelled):
        receipts.execute_digest("job", "original", interrupt)
    attempt = receipts.lookup("job")["attempt_id"]
    decision = {"attempt_id": attempt, "request_digest": "original", "outcome": "no_effect", "evidence": "void 027"}
    assert receipts.reconcile("job", decision) == InvocationReceipts(tmp_path).reconcile("job", decision)

    def at_capacity():
        if outage:
            with closing(sqlite3.connect(receipts.path)) as db:
                db.execute("CREATE TRIGGER down BEFORE UPDATE ON receipts BEGIN SELECT RAISE(ABORT, 'full'); END")
        return 429, {"retry_after": 1}

    if outage:
        with pytest.raises(ReceiptError, match="storage unavailable"):
            receipts.execute_digest("job", "original", at_capacity)
        with closing(sqlite3.connect(receipts.path)) as db:
            db.execute("DROP TRIGGER down")
    else:
        assert receipts.execute_digest("job", "original", at_capacity)[0] == 429
    assert receipts.lookup("job")["state"] == "retry_authorized"
    with pytest.raises(ReceiptError, match="different invocation"):
        receipts.execute_digest("job", "other", pytest.fail)
    with pytest.raises(ProcessCancelled):
        receipts.execute_digest("job", "original", interrupt)
    with pytest.raises(ReceiptError, match="different attempt"):
        receipts.reconcile("job", decision)
    assert receipts.lookup("job")["state"] == "outcome_unknown"


def test_solve_and_mcp_digests_are_isolated_from_invoke(tmp_path):
    effects = []

    def operation():
        effects.append("written")
        return 200, {"output": len(effects)}

    receipts = InvocationReceipts(tmp_path)
    invoke = receipts.execute("shared", "cap", {"raw_text": "ab"}, operation)
    assert invoke == (200, {"output": 1}, False)
    with pytest.raises(ReceiptError) as caught:
        receipts.execute_digest(
            "shared",
            solve_request_digest({"raw_text": "ab"}, ["reversed_text"]),
            operation,
        )
    assert caught.value.payload["code"] == "idempotency_conflict"
    assert request_digest("cap", {"raw_text": "ab"}) != solve_request_digest(
        {"raw_text": "ab"}, ["reversed_text"]
    )
    assert solve_request_digest({"raw_text": "ab"}, ["reversed_text"]) != solve_request_digest(
        {"raw_text": "ab"}, ["reversed_text"], dry_run=True
    )
    assert solve_request_digest({"raw_text": "ab"}, ["reversed_text"]) != solve_request_digest(
        {"raw_text": "ab"}, ["reversed_text"], forage=["shout-lab"]
    )
    assert mcp_call_digest("text-reverser", {"raw_text": "ab"}) != request_digest(
        "capability.absorbed-text-reverser", {"raw_text": "ab"}
    )
    solve_ok = receipts.execute_digest(
        "solve-key", solve_request_digest({"raw_text": "ab"}, ["reversed_text"]), operation
    )
    solve_replay = receipts.execute_digest(
        "solve-key", solve_request_digest({"raw_text": "ab"}, ["reversed_text"]), operation
    )
    assert solve_ok == (200, {"output": 2}, False)
    assert solve_replay == (200, {"output": 2}, True)
    mcp_ok = receipts.execute_digest(
        "mcp-key", mcp_call_digest("append-event", {"label": "once"}), operation
    )
    mcp_replay = receipts.execute_digest(
        "mcp-key", mcp_call_digest("append-event", {"label": "once"}), operation
    )
    assert mcp_ok[2] is False and mcp_replay[2] is True
    assert effects == ["written", "written", "written"]


def test_process_cancelled_leaves_keyed_reservation_unknown(tmp_path):
    effects = []

    def operation():
        effects.append("written")
        raise ProcessCancelled()

    receipts = InvocationReceipts(tmp_path)
    with pytest.raises(ProcessCancelled):
        receipts.execute_digest("cancel-key", solve_request_digest({"a": 1}, ["b"]), operation)
    assert receipts.lookup("cancel-key")["state"] == "outcome_unknown"
    with pytest.raises(ReceiptError) as replay:
        receipts.execute_digest("cancel-key", solve_request_digest({"a": 1}, ["b"]), operation)
    assert replay.value.status == 409
    assert effects == ["written"]


def test_error_responses_are_durable_even_after_side_effect(tmp_path):
    effects = []

    def operation():
        effects.append("written")
        return 502, {"ok": False, "error": "tool exited after append"}

    first = InvocationReceipts(tmp_path).execute("work", "cap", {}, operation)
    second = InvocationReceipts(tmp_path).execute("work", "cap", {}, operation)
    assert first[:2] == second[:2]
    assert second[2] is True
    assert effects == ["written"]
