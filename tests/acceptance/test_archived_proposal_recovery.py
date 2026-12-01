"""Replay a stranded proposal through live review and the public offline command."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent.github_growth import app, build_proposal_evidence_package, synthesize_digest_proposals
from blackhole_agent.proposal_eval import signals_from_digest_items


def observe(root):
    source_url = "https://github.com/example/atlas/issues/7"
    item = {"item_id": "issue-7", "source_url": source_url, "event_kind": "IssuesEvent",
            "summary": "example/atlas: inspect the export", "risk_flags": ["privacy-leakage"], "confidence": 0.9}
    digest = {"digest_id": "poll-7", "items": [item]}
    package = build_proposal_evidence_package(digest)
    candidate = {"proposal_id": "check-export", "kind": "test", "summary": "Check the export",
                 "evidence_refs": ["issue-7"], "validation_task": "Review locally",
                 "rationale": "The export changed.", "uncertainty": "The report lacks a sample."}
    body = json.dumps({"schema_version": 1, "input_digest_id": "poll-7", "proposals": [candidate]}, indent=2)
    frame = "```json\n" + body + "\n```"
    reply = "I have finished reading the résumé." + frame
    review_path = root / "llm-proposal-review-poll.json"
    evidence = root / "proposal-evidence-package-poll.json"
    messages = root / "proposal-synthesis"
    messages.mkdir()
    message = messages / "grok-last-message-earlier.md"
    (messages / "grok-last-message-later.md").write_text(reply.replace("check-export", "wrong"), encoding="utf-8")
    evidence.write_text(json.dumps(package), encoding="utf-8")

    def archive(text, reason="LLM proposal response was not valid JSON: Expecting value at line 1"):
        receipt = {"schema_version": 1, "status": "rejected", "mode": "hybrid", "input_digest_id": "poll-7",
                   "reason": reason,
                   "input_hash": hashlib.sha256(json.dumps(package, sort_keys=True).encode()).hexdigest(),
                   "output_hash": hashlib.sha256(text.encode()).hexdigest()}
        review_path.write_text(json.dumps(receipt), encoding="utf-8")
        message.write_bytes(text.replace("\n", "\r\n").encode())

    def snapshot():
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def recover():
        before = snapshot()
        with patch("socket.socket.connect", side_effect=AssertionError("network access")), \
             patch("subprocess.Popen", side_effect=AssertionError("provider launch")):
            result = CliRunner().invoke(app, ["--recover-proposal-review", str(review_path)])
        try:
            payload = json.loads(result.stdout)
            proposals = payload["proposals"] if payload["ok"] is (result.exit_code == 0) else None
        except (ValueError, KeyError):
            proposals = None
        return result.exit_code, proposals, before == snapshot()

    archive(reply)
    code, proposals, intact = recover()
    rows = [(p["proposal_id"], p["evidence_urls"], p["implementation_scope"], p["validation_gate"])
            for p in proposals or []]
    with patch("blackhole_agent.github_growth.run_proposal_interpretation_kernel", return_value=reply):
        live = synthesize_digest_proposals(digest, signals_from_digest_items(digest), [], mode="llm",
                                           output_dir=root / "live", repo_path=root)
    live_ids = [p["proposal_id"] for p in live if p["proposal_source"] == "llm_interpretation"]
    refusals = {}
    for case, text in {"two_answers": frame + "\n" + frame, "open_fence": frame[:-3],
                       "truncated_json": "```json\n" + body[:-1] + "\n```",
                       "unknown_ref": frame.replace('"issue-7"', '"missing"')}.items():
        archive(text)
        refusals[case] = recover()
    archive(reply, reason="no valid proposals")
    refusals["policy_rejection"] = recover()
    archive(reply)
    message.write_text(reply + " changed", encoding="utf-8")
    wrong_reply = recover()
    message.write_text(reply, encoding="utf-8")
    package["items"][0]["source_url"] += "/changed"
    evidence.write_text(json.dumps(package), encoding="utf-8")
    wrong_evidence = recover()
    observed = {"live_proposals": live_ids, "recovered": rows, "exit": code, "invalid_reviews": refusals,
                "changed_reply": wrong_reply, "changed_evidence": wrong_evidence, "archive_intact": intact}
    passed = (code == 0 and intact and live_ids == ["check-export"] and all(r == (1, [], True) for r in refusals.values())
              and wrong_reply == wrong_evidence == (1, [], True)
              and rows == [("check-export", [source_url], "reviewable_proposal_only", "privacy-leakage-human-review")])
    return {"passed": passed, "observed": observed}


def test_archived_proposal_recovery(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
