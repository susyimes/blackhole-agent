"""Hermetic tests for the global in-flight tool admission limiter."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier

import pytest

from blackhole_agent.invocation_admission import (
    DEFAULT_MAX_INFLIGHT,
    MAX_INFLIGHT_ENV,
    AdmissionError,
    AdmissionLimited,
    AdmissionLimiter,
    parse_max_inflight,
)
from blackhole_agent.invocation_receipts import InvocationReceipts, ReceiptError


def test_parse_max_inflight_clamps_and_falls_back() -> None:
    assert parse_max_inflight(None) == DEFAULT_MAX_INFLIGHT
    assert parse_max_inflight("") == DEFAULT_MAX_INFLIGHT
    assert parse_max_inflight("nope") == DEFAULT_MAX_INFLIGHT
    assert parse_max_inflight("0") == DEFAULT_MAX_INFLIGHT
    assert parse_max_inflight("99999") == DEFAULT_MAX_INFLIGHT
    assert parse_max_inflight("1") == 1
    assert parse_max_inflight("8") == 8


def test_limiter_refuses_when_full_then_releases() -> None:
    limiter = AdmissionLimiter()
    limiter.configure(1)
    limiter.acquire()
    with pytest.raises(AdmissionLimited) as caught:
        limiter.acquire()
    assert caught.value.max_inflight == 1
    assert caught.value.inflight == 1
    assert caught.value.payload()["violation"] == "admission_limited"
    limiter.release()
    limiter.acquire()
    limiter.release()
    snap = limiter.snapshot()
    assert snap == {"inflight": 0, "max_inflight": 1}


def test_limiter_reads_env_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = AdmissionLimiter()
    monkeypatch.setenv(MAX_INFLIGHT_ENV, "2")
    assert limiter.max_inflight() == 2
    monkeypatch.setenv(MAX_INFLIGHT_ENV, "not-a-number")
    assert limiter.max_inflight() == DEFAULT_MAX_INFLIGHT


def test_slot_context_releases_on_error() -> None:
    limiter = AdmissionLimiter()
    limiter.configure(1)
    with pytest.raises(RuntimeError):
        with limiter.slot():
            raise RuntimeError("boom")
    limiter.acquire()
    limiter.release()


def test_concurrent_acquire_never_exceeds_cap() -> None:
    limiter = AdmissionLimiter()
    limiter.configure(2)
    acquired = []
    refused = []

    def attempt() -> None:
        try:
            limiter.acquire()
            acquired.append(1)
        except AdmissionLimited:
            refused.append(1)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: attempt(), range(8)))
    assert len(acquired) == 2
    assert len(refused) == 6
    limiter.release()
    limiter.release()


def test_independent_limiters_race_for_two_slots(tmp_path) -> None:
    barrier = Barrier(6, timeout=10)

    def attempt(_):
        limiter = AdmissionLimiter()
        limiter.configure(2)
        barrier.wait()
        with ExitStack() as holder:
            try:
                holder.enter_context(limiter.slot(tmp_path))
                admitted = True
            except AdmissionLimited:
                admitted = False
            barrier.wait()  # Keep every admitted lease until all reservations finish.
            return admitted

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(attempt, range(6))) == 2


def test_stricter_owner_limits_peers_until_release(tmp_path) -> None:
    small, large = AdmissionLimiter(), AdmissionLimiter()
    small.configure(1)
    large.configure(3)
    with small.slot(tmp_path):
        assert large.snapshot(tmp_path) == {"inflight": 1, "max_inflight": 1}
        assert small.snapshot(tmp_path / "other")["inflight"] == 0
        with pytest.raises(AdmissionLimited):
            with large.slot(tmp_path):
                pytest.fail("exceeded the active owner's limit")
    with large.slot(tmp_path), large.slot(tmp_path):
        assert small.snapshot(tmp_path) == {"inflight": 2, "max_inflight": 1}
    assert large.snapshot(tmp_path) == {"inflight": 0, "max_inflight": 3}


def test_unavailable_store_refuses_before_spending_a_slot(tmp_path) -> None:
    limiter = AdmissionLimiter()
    (tmp_path / ".blackhole-agent").write_text("not a directory")
    with pytest.raises(AdmissionError, match="admission_store_unavailable"):
        with limiter.slot(tmp_path):
            pytest.fail("admitted without shared accounting")
    assert limiter.snapshot()["inflight"] == 0


def test_sequence_takes_one_slot_on_first_use_and_releases_it_on_error(tmp_path) -> None:
    owner, peer = AdmissionLimiter(), AdmissionLimiter()
    owner.configure(1)
    with pytest.raises(RuntimeError, match="end request"), owner.sequence(tmp_path):
        assert peer.snapshot(tmp_path)["inflight"] == 0
        with owner.slot(tmp_path):
            with pytest.raises(AdmissionLimited), owner.slot(tmp_path):
                pytest.fail("overlapping tool borrowed the occupied slot")
        assert peer.snapshot(tmp_path)["inflight"] == 1
        with owner.slot(tmp_path):
            assert owner.snapshot()["inflight"] == 1
        with pytest.raises(AdmissionLimited), peer.slot(tmp_path):
            pytest.fail("peer took the reserved slot")
        raise RuntimeError("end request")
    assert owner.snapshot()["inflight"] == peer.snapshot(tmp_path)["inflight"] == 0


def test_sequence_reservation_is_specific_to_the_thread_and_root(tmp_path) -> None:
    owner = AdmissionLimiter()
    owner.configure(1)
    with owner.sequence(tmp_path):
        with owner.slot(tmp_path):
            pass
        with pytest.raises(AdmissionLimited), owner.slot(tmp_path / "other"):
            pytest.fail("another root borrowed the reserved slot")

        def concurrent_tool():
            with owner.slot(tmp_path):
                pytest.fail("another thread borrowed the reserved slot")

        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(AdmissionLimited):
            pool.submit(concurrent_tool).result(timeout=5)


def test_receipts_drop_429_reservation(tmp_path) -> None:
    store = InvocationReceipts(tmp_path)

    def refuse() -> tuple[int, dict]:
        return 429, {"ok": False, "error": "too many", "violation": "admission_limited"}

    status, payload, replayed = store.execute("k1", "capability.absorbed-x", {"a": 1}, refuse)
    assert status == 429 and replayed is False and payload["ok"] is False
    with pytest.raises(ReceiptError) as caught:
        store.lookup("k1")
    assert caught.value.status == 404

    def ok() -> tuple[int, dict]:
        return 200, {"ok": True, "output": {"reversed_text": "a"}}

    status, payload, replayed = store.execute("k1", "capability.absorbed-x", {"a": 1}, ok)
    assert status == 200 and replayed is False and payload["ok"] is True
