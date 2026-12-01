"""Replay publication failures against a real Git receiving branch."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.unbound import publish_lineage


ACCESS_ERROR = "fatal: unable to access 'https://github.com/susyimes/blackhole-agent.git/': "
EMPTY_REPLY = ACCESS_ERROR + "Empty reply from server\n"
CONNECT = ACCESS_ERROR + "Failed to connect to github.com port 443 after 21097 ms: Could not connect to server\n"
DNS = ACCESS_ERROR + "Could not resolve host: github.com\n"
HANDSHAKE = "schannel: failed to receive handshake, SSL/TLS connection failed"
CLOSE_NOTIFY = "schannel: server closed abruptly (missing close_notify)"
REWIND = "error: unable to rewind rpc post data - try increasing http.postBuffer\n"
UNRELATED = "fatal: repository not found\n"
RULE_ENGINE_FAILURE = (
    "remote: fatal error in commit_refs_rules        \n"
    "To https://github.com/susyimes/blackhole-agent.git\n"
    " ! [remote rejected]     8a411e337be465066583b08e8f0a101413964127 -> main "
    "(fatal error in commit_refs_rules\n)\n"
    "error: failed to push some refs to 'https://github.com/susyimes/blackhole-agent.git'\n"
)


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def observe(root):
    writer, receiver = root / "writer", root / "receiver.git"
    git(root, "init", "-qb", "main", str(writer))
    git(writer, "config", "user.email", "publish@test.local")
    git(writer, "config", "user.name", "Publish Test")
    for label in ("seed", "peer", "release"):
        git(writer, "commit", "--allow-empty", "-qm", label)
    release, peer, seed = git(writer, "rev-list", "HEAD").splitlines()
    diverged = git(writer, "commit-tree", "HEAD^{tree}", "-m", "unrelated")
    ref = "refs/heads/main"
    git(root, "init", "--bare", "-q", str(receiver))
    git(receiver, "config", "receive.denyNonFastForwards", "true")
    git(writer, "push", str(receiver), f"{peer}:refs/heads/peer")

    def exercise(name, diagnostic, expected):
        git(receiver, "update-ref", ref, seed)
        if name == "policy_denial":
            hook = receiver / "hooks" / "pre-receive"
            hook.write_bytes(b'#!/bin/sh\necho "fatal error in commit_refs_rules" >&2\nexit 1\n')
            hook.chmod(0o755)
        pushes = []
        lookups_at_push = []
        lookups = 0

        def transport(command, **kwargs):
            nonlocal lookups
            if "ls-remote" in command:
                lookups += 1
                if name == "unrelated_lookup" or (name == "lookup" and lookups == 1):
                    return subprocess.CompletedProcess(command, 1, "", diagnostic)
            if "push" in command:
                pushes.append(command)
                lookups_at_push.append(lookups)
                if name == "peer_advanced" and len(pushes) == 1:
                    git(receiver, "update-ref", ref, peer)
                if diagnostic and name != "lookup" and (len(pushes) == 1 or name.startswith("persistent")):
                    return subprocess.CompletedProcess(command, 1, "", diagnostic)
            return subprocess.run(command, **kwargs)

        result = publish_lineage(writer, diverged if name == "mismatch" else release,
                                 str(receiver), "main", command_runner=transport)
        head = git(receiver, "rev-parse", ref)
        ok, attempts, expected_head, reason = expected
        adjustment = ["-c", "http.postBuffer=524288000"] if name == "post_buffer" else []
        retry_ok = len(pushes) < 2 or (
            lookups_at_push[0] < lookups_at_push[1] and pushes[1] == ["git", *adjustment, *pushes[0][1:]]
        )
        if pushes:
            retry_ok &= f"--force-with-lease={ref}:{seed}" in pushes[0]
            retry_ok &= not any(arg.startswith("http.postBuffer=") for arg in pushes[0])
        met = ((result.ok, len(pushes), head) == (ok, attempts, expected_head) and reason in result.error and retry_ok
               and (not ok or result.remote_after == release)
               and (name != "lookup" or lookups == 3) and (name != "unrelated_lookup" or lookups == 1))
        return dict(met=met, ok=result.ok, attempts=len(pushes), head=head, lookups=lookups,
                    retry_ok=retry_ok, error=result.error)

    recovered = (True, 2, release, "")
    cases = {
        "empty_reply": (EMPTY_REPLY, recovered), "connect": (CONNECT, recovered), "dns": (DNS, recovered),
        "handshake": (HANDSHAKE, recovered), "post_buffer": (REWIND + CLOSE_NOTIFY, recovered),
        "lookup": (EMPTY_REPLY, (True, 1, release, "")),
        "persistent_transport": (EMPTY_REPLY, (False, 2, seed, "Empty reply")),
        "mismatch": ("", (False, 0, seed, "remote-head mismatch")),
        "unrelated_lookup": (UNRELATED, (False, 0, seed, "repository not found")),
        "rule_engine_failure": (RULE_ENGINE_FAILURE, recovered),
        "persistent_rule_engine_failure": (RULE_ENGINE_FAILURE, (False, 2, seed, "commit_refs_rules")),
        "peer_advanced": (RULE_ENGINE_FAILURE, (False, 1, peer, "Receiving branch changed")),
        "other_ref_refused": (RULE_ENGINE_FAILURE.replace("-> main", "-> mirror"),
                              (False, 1, seed, "commit_refs_rules")),
        "policy_denial": ("", (False, 1, seed, "pre-receive hook declined")),
    }
    rows = {name: exercise(name, *params) for name, params in cases.items()}
    return {"passed": all(row["met"] for row in rows.values()), "observed": rows}


def test_publication_retries(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        with tempfile.TemporaryDirectory(prefix="http-publication-") as directory:
            outcome = observe(Path(directory))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        outcome = {"passed": False, "observed": {"error": str(error)}}
    print(json.dumps(outcome, sort_keys=True))
