"""Unit checks for fail-closed inbound webhook configuration and HMAC."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from blackhole_agent.file_guard import file_guard
from blackhole_agent.invocation_admission import AdmissionLimited
from blackhole_agent.invocation_webhooks import (
    DELIVERIES_RELATIVE,
    RUNS_RELATIVE,
    WEBHOOK_DELIVERY_LIMIT_ENV,
    WebhookConfigError,
    WebhookError,
    WebhookPlane,
    parse_hooks_path,
    parse_webhook_hook_clause,
    resolve_webhook_config,
    sign_webhook_body,
)


def test_parse_hooks_path_rejects_nested_and_root() -> None:
    assert parse_hooks_path("/hooks/shout") == "shout"
    assert parse_hooks_path("/hooks/") == ""
    assert parse_hooks_path("/hooks") == ""
    assert parse_hooks_path("/hooks/shout/extra") is None
    assert parse_hooks_path("/invoke") is None


def test_parse_clause_and_resolve_config() -> None:
    name, cap = parse_webhook_hook_clause("shout=capability.absorbed-webhook-shout")
    assert name == "shout"
    assert cap == "capability.absorbed-webhook-shout"
    config = _config()
    assert config.enabled is True
    assert config.capability_id("shout") == "capability.absorbed-webhook-shout"
    assert config.health() == {"webhook_hooks": True, "webhook_hook_count": 1}
    limited = resolve_webhook_config("webhook-secret", ["shout=cap"], env={WEBHOOK_DELIVERY_LIMIT_ENV: "17"})
    assert limited.delivery_limit == 17


def test_resolve_config_fail_closed_without_pair() -> None:
    assert resolve_webhook_config(None, None, env={}).enabled is False
    with pytest.raises(WebhookConfigError):
        resolve_webhook_config("webhook-secret", None, env={})
    with pytest.raises(WebhookConfigError):
        resolve_webhook_config(None, ["shout=capability.absorbed-webhook-shout"], env={})


@pytest.mark.parametrize("value", ["zero", "0", "-1"])
def test_invalid_delivery_limit_refuses_enabled_hooks(value):
    with pytest.raises(WebhookConfigError, match=WEBHOOK_DELIVERY_LIMIT_ENV):
        resolve_webhook_config("webhook-secret", ["shout=cap"], env={WEBHOOK_DELIVERY_LIMIT_ENV: value})


def test_disabled_plane_is_404(tmp_path: Path) -> None:
    plane = WebhookPlane(tmp_path, resolve_webhook_config(env={}))
    assert plane.health()["webhook_replay_guard"] is False
    with pytest.raises(WebhookError) as caught:
        plane.accept_post("shout", b'{"input":{}}', "sha256=dead")
    assert caught.value.status == 404
    assert caught.value.error == "webhook_disabled"


def _config():
    return resolve_webhook_config(
        "webhook-secret",
        ["shout=capability.absorbed-webhook-shout"],
        env={},
    )


def _body(text: str) -> bytes:
    return json.dumps({"input": {"text": text}}, separators=(",", ":")).encode("utf-8")


def _invoke_ok(root, capability_id, provided_input, *, cancel_event=None):
    return {
        "ok": True,
        "capability_id": capability_id,
        "output": {"echo_output": provided_input.get("text")},
        "invocation_id": "inv-1",
        "artifacts": [],
    }


def _wait_completed(plane: WebhookPlane, run_id: str) -> dict:
    deadline = time.time() + 2
    record = plane.get_run(run_id)
    while record["status"] in {"accepted", "running"} and time.time() < deadline:
        time.sleep(0.02)
        record = plane.get_run(run_id)
    return record


def test_identical_body_is_refused_across_process_restart(tmp_path: Path) -> None:
    calls: list[dict] = []

    def invoke(root, capability_id, provided_input, *, cancel_event=None):
        assert capability_id == "capability.absorbed-webhook-shout"
        calls.append(dict(provided_input))
        return _invoke_ok(root, capability_id, provided_input, cancel_event=cancel_event)

    config = _config()
    plane = WebhookPlane(tmp_path, config, invoke=invoke)
    assert plane.health()["webhook_replay_guard"] is True
    body = _body("once")
    signature = sign_webhook_body("webhook-secret", body)
    accepted = plane.accept_post("shout", body, signature)
    assert accepted["status"] == "accepted"
    completed = _wait_completed(plane, accepted["run_id"])
    assert completed["status"] == "completed" and completed["output"] == {"echo_output": "once"}
    assert completed["invocation_id"] == "inv-1"
    with pytest.raises(WebhookError) as replayed:
        plane.accept_post("shout", body, signature)
    assert replayed.value.status == 409
    assert replayed.value.error == "webhook_replayed"
    assert replayed.value.extra == {"run_id": accepted["run_id"]}
    restarted = WebhookPlane(tmp_path, config, invoke=invoke)
    with pytest.raises(WebhookError) as persisted:
        restarted.accept_post("shout", body, signature)
    assert persisted.value.status == 409
    assert persisted.value.extra == replayed.value.extra
    fresh = _body("twice")
    second = restarted.accept_post("shout", fresh, sign_webhook_body("webhook-secret", fresh))
    assert second["run_id"] != accepted["run_id"]
    assert _wait_completed(restarted, second["run_id"])["output"] == {"echo_output": "twice"}
    assert calls == [{"text": "once"}, {"text": "twice"}]


def test_failed_signature_and_unknown_hook_do_not_burn_the_body(tmp_path: Path) -> None:
    config = _config()
    plane = WebhookPlane(tmp_path, config, invoke=_invoke_ok)
    body = _body("later")
    signature = sign_webhook_body("webhook-secret", body)
    with pytest.raises(WebhookError) as wrong:
        plane.accept_post("shout", body, "sha256=00")
    assert wrong.value.status == 401 and wrong.value.error == "webhook_signature_invalid"
    with pytest.raises(WebhookError) as unknown:
        plane.accept_post("other", body, signature)
    assert unknown.value.status == 404
    invalid = b"not-json"
    with pytest.raises(WebhookError) as malformed:
        plane.accept_post("shout", invalid, sign_webhook_body("webhook-secret", invalid))
    assert malformed.value.status == 400
    assert not list((tmp_path / ".blackhole-agent" / "webhook-runs").glob("*.json"))
    accepted = plane.accept_post("shout", body, signature)
    assert accepted["status"] == "accepted"
    store = json.loads((tmp_path / ".blackhole-agent" / "webhook-deliveries.json").read_text(encoding="utf-8"))
    fingerprints = store["fingerprints"]
    assert hashlib.sha256(body).hexdigest() in fingerprints
    assert hashlib.sha256(invalid).hexdigest() not in fingerprints


def test_fingerprint_eviction_preserves_order_with_legacy_receipts(tmp_path):
    store = tmp_path / ".blackhole-agent" / "webhook-deliveries.json"
    store.parent.mkdir()
    body = _body("legacy")
    store.write_text(json.dumps({"schema_version": 1, "fingerprints": [hashlib.sha256(body).hexdigest()]}))
    plane = WebhookPlane(tmp_path, _config(), invoke=_invoke_ok, delivery_limit=2)

    def post(raw):
        return plane.accept_post("shout", raw, sign_webhook_body("webhook-secret", raw))

    first = post(_body("new"))
    assert _wait_completed(plane, first["run_id"])["status"] == "completed"
    with pytest.raises(WebhookError) as legacy:
        post(body)
    assert legacy.value.payload == {"ok": False, "error": "webhook_replayed"}
    next_run = post(_body("newer"))
    assert _wait_completed(plane, next_run["run_id"])["status"] == "completed"
    accepted = post(body)
    assert _wait_completed(plane, accepted["run_id"])["output"] == {"echo_output": "legacy"}
    with pytest.raises(WebhookError) as held:
        post(_body("newer"))
    assert held.value.status == 409 and held.value.extra == {"run_id": next_run["run_id"]}
    assert post(_body("new"))["status"] == "accepted"


def test_live_pre_outbox_worker_keeps_its_receipt_when_finished_deliveries_age_out(tmp_path):
    config = _config()
    plane = WebhookPlane(tmp_path, config, invoke=_invoke_ok, delivery_limit=2)
    raw = _body("in progress")
    fingerprint = hashlib.sha256(raw).hexdigest()
    receipt = {"run_id": "a" * 32, "created_at": "2026-01-01T00:00:00Z",
               "hook": "shout", "capability_id": config.capability_id("shout")}
    path = tmp_path / RUNS_RELATIVE / (receipt["run_id"] + ".json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(receipt, schema_version=2, status="running")), encoding="utf-8")
    index = {"fingerprints": [fingerprint, hashlib.sha256(b"finished").hexdigest()], "receipts": {fingerprint: receipt}}
    (tmp_path / DELIVERIES_RELATIVE).write_text(json.dumps(index), encoding="utf-8")
    try:
        with file_guard(path):
            fresh = _body("fresh")
            run = plane.accept_post("shout", fresh, sign_webhook_body(config.secret, fresh))
            assert _wait_completed(plane, run["run_id"])["status"] == "completed"
            with pytest.raises(WebhookError) as duplicate:
                plane.accept_post("shout", raw, sign_webhook_body(config.secret, raw))
            assert duplicate.value.status == 409 and duplicate.value.extra == {"run_id": receipt["run_id"]}
        assert plane.get_run(receipt["run_id"])["status"] == "interrupted"
    finally:
        plane.stop()


def test_capacity_error_from_dispatched_tool_is_terminal(tmp_path):
    effects = []

    def invoke(root, capability_id, inputs, **kwargs):
        effects.append(inputs)
        raise AdmissionLimited(1, 1)

    plane = WebhookPlane(tmp_path, _config(), invoke=invoke)
    raw = _body("attempted")
    signature = sign_webhook_body(plane.config.secret, raw)
    try:
        run = plane.accept_post("shout", raw, signature)
        assert _wait_completed(plane, run["run_id"])["status"] == "failed"
        with pytest.raises(WebhookError) as duplicate:
            plane.accept_post("shout", raw, signature)
        assert duplicate.value.status == 409 and duplicate.value.extra == {"run_id": run["run_id"]}
        assert effects == [{"text": "attempted"}]
    finally:
        plane.stop()


@pytest.mark.parametrize("hook, clause", [
    ("alias", "alias=capability.absorbed-webhook-shout"), ("shout", "shout=other"),
])
def test_duplicate_for_a_different_binding_does_not_disclose_original_run(tmp_path, hook, clause):
    body = _body("a receipt")
    signature = sign_webhook_body("webhook-secret", body)
    origin = WebhookPlane(tmp_path, _config(), invoke=_invoke_ok)
    accepted = origin.accept_post("shout", body, signature)
    assert _wait_completed(origin, accepted["run_id"])["status"] == "completed"
    config = resolve_webhook_config("webhook-secret", [clause], env={})
    with pytest.raises(WebhookError) as mismatch:
        WebhookPlane(tmp_path, config, invoke=_invoke_ok).accept_post(hook, body, signature)
    assert mismatch.value.status == 409
    assert mismatch.value.extra == {}


def test_worker_start_failure_keeps_the_private_job_for_a_matching_replica(tmp_path, monkeypatch):
    from threading import Thread

    def unavailable(_):
        raise RuntimeError("fixture cannot start a worker")

    calls = []
    plane = WebhookPlane(tmp_path, _config(), invoke=lambda *args, **kwargs: calls.append(args))
    body = _body("held")
    signature = sign_webhook_body("webhook-secret", body)
    with monkeypatch.context() as patch:
        patch.setattr(Thread, "start", unavailable)
        with pytest.raises(WebhookError) as failure:
            plane.accept_post("shout", body, signature)
    assert failure.value.status == 503
    run_id = failure.value.extra["run_id"]
    pending = plane.get_run(run_id)
    assert pending["status"] == "accepted" and "pending_input" not in pending
    with pytest.raises(WebhookError) as retry:
        plane.accept_post("shout", body, signature)
    assert retry.value.status == 409 and retry.value.extra == {"run_id": run_id}
    wrong_route = resolve_webhook_config("webhook-secret", ["shout=other"], env={})
    wrong = WebhookPlane(tmp_path, wrong_route, invoke=lambda *args, **kwargs: pytest.fail("wrong binding dispatched"))
    survivor = WebhookPlane(tmp_path, _config(), invoke=lambda *args, **kwargs: calls.append(args))
    try:
        wrong.start()
        survivor.start()
        assert _wait_completed(survivor, run_id)["status"] == "completed"
        assert len(calls) == 1 and calls[0][2] == {"text": "held"}
        saved = tmp_path / ".blackhole-agent" / "webhook-runs" / f"{run_id}.json"
        assert "pending_input" not in json.loads(saved.read_text(encoding="utf-8"))
    finally:
        survivor.stop()
        wrong.stop()


def test_failed_publication_cannot_start_a_tool_or_burn_the_next_attempt(tmp_path, monkeypatch):
    import blackhole_agent.invocation_webhooks as webhooks

    save = webhooks.atomic_write_json
    calls = []

    def fail_index(path, record, **kwargs):
        if path.name == "webhook-deliveries.json":
            raise OSError("fixture failed to publish the reservation")
        save(path, record, **kwargs)

    def invoke(root, capability_id, provided_input, **kwargs):
        calls.append(provided_input["text"])
        return _invoke_ok(root, capability_id, provided_input, **kwargs)

    plane = WebhookPlane(tmp_path, _config(), invoke=invoke)
    body = _body("once")
    signature = sign_webhook_body("webhook-secret", body)
    with monkeypatch.context() as patch:
        patch.setattr(webhooks, "atomic_write_json", fail_index)
        with pytest.raises(WebhookError) as failure:
            plane.accept_post("shout", body, signature)
    assert failure.value.status == 500 and calls == []
    assert not list((tmp_path / ".blackhole-agent" / "webhook-runs").glob("*.json"))
    accepted = plane.accept_post("shout", body, signature)
    assert _wait_completed(plane, accepted["run_id"])["status"] == "completed"
    assert calls == ["once"]


def test_committed_reservation_recovers_when_its_run_record_could_not_be_written(tmp_path, monkeypatch):
    import blackhole_agent.invocation_webhooks as webhooks

    save = webhooks.atomic_write_json
    original_ids, calls = [], []

    def fail_run(path, record, **kwargs):
        if path.parent.name == "webhook-runs":
            original_ids.append(record["run_id"])
            raise OSError("fixture failed to write the accepted run")
        save(path, record, **kwargs)

    def send(plane):
        body = _body("reserved")
        return plane.accept_post("shout", body, sign_webhook_body("webhook-secret", body))

    def invoke(*args, **kwargs):
        calls.append(args)
        return {}

    with monkeypatch.context() as patch:
        patch.setattr(webhooks, "atomic_write_json", fail_run)
        with pytest.raises(WebhookError) as failure:
            send(WebhookPlane(tmp_path, _config(), invoke=invoke))
    assert failure.value.status == 500
    survivor = WebhookPlane(tmp_path, _config(), invoke=invoke)
    with pytest.raises(WebhookError) as retry:
        send(survivor)
    assert retry.value.status == 409
    run = survivor.get_run(retry.value.extra["run_id"])
    assert original_ids == [run["run_id"]]
    assert run["status"] == "interrupted" and calls == []
