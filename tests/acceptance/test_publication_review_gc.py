"""Deliver the exact merge offered to two independent Git receivers across pruning and restart."""

import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blackhole_agent.unbound import publish_lineage


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def observe(root):
    writer, replacement = root / "writer", root / "replacement"
    primary, mirror = (root / name for name in ("primary.git", "mirror.git"))
    git(root, "init", "-qb", "main", str(writer))
    git(writer, "config", "user.name", "Publisher")
    git(writer, "config", "user.email", "release@example.invalid")
    git(writer, "commit", "--allow-empty", "-qm", "base")
    seed = git(writer, "rev-parse", "HEAD")

    def commit(name):
        (writer / name).write_text(name, encoding="ascii")
        git(writer, "add", name)
        git(writer, "commit", "-qm", name)
        return git(writer, "rev-parse", "HEAD")

    release = commit("release")
    before = []
    for peer in (primary, mirror):
        git(writer, "switch", "--detach", seed)
        before.append(commit(peer.stem))
        git(root, "init", "-q", "--bare", str(peer))
        git(writer, "push", str(peer), "HEAD:refs/heads/main")
        hook = peer / "hooks" / "pre-receive"
        hook.write_bytes(b'#!/bin/sh\ncat >> attempts\ntest ! -e hold\n')
        hook.chmod(0o755)
        (peer / "hold").touch()
    git(writer, "switch", "main")

    def configure(repo):
        git(repo, "remote", "add", "out", primary.as_posix())
        for peer in (primary, mirror):
            git(repo, "remote", "set-url", "--add", "--push", "out", peer.as_posix())

    def publish(repo, receipt="review.json"):
        reply = subprocess.check_output([sys.executable, __file__, str(repo), release, str(root / receipt)],
                                        text=True, timeout=35)
        return json.loads(reply)

    def heads():
        return [git(peer, "rev-parse", "main") for peer in (primary, mirror)]

    configure(writer)
    held = publish(writer)
    approved = (primary / "attempts").read_text(encoding="ascii").split()[1]
    untouched = heads() == before
    git(writer, "reflog", "expire", "--expire=now", "--all")
    git(writer, "gc", "--prune=now")

    # The replacement has the saved review and only the source branch. Neither peer has accepted the merge yet.
    git(root, "clone", "-q", "--no-local", "--single-branch", str(writer), str(replacement))
    configure(replacement)
    missing = subprocess.run(["git", "cat-file", "-e", approved], cwd=replacement, stderr=subprocess.PIPE).returncode != 0
    unavailable = publish(replacement)
    refused_substitute = not unavailable["ok"] and not unavailable["command"] and heads() == before

    (primary / "hold").unlink()
    partial = publish(writer)
    landed_first = heads() == [approved, before[1]]
    observed = dict(offered=approved, first_refused=not held["ok"] and untouched, refused_substitute=refused_substitute,
                    primary_after_prune=heads()[0], replacement_lacked_merge=missing, retry_error=partial["error"])
    if not landed_first:
        return {"passed": False, "observed": observed}

    advanced = git(primary, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit-tree",
                   "main^{tree}", "-p", approved, "-m", "peer advanced after receiving the release")
    git(primary, "update-ref", "refs/heads/main", advanced, approved)
    (mirror / "hold").unlink()
    saved = json.loads((root / "review.json").read_bytes())
    legacy = {key: saved[key] for key in ("source", "tip", "receivers", "before", "delivered")}
    (root / "copied.json").write_text(json.dumps(legacy), encoding="utf-8")
    with ThreadPoolExecutor(2) as callers:
        resumed = list(callers.map(publish, (replacement, replacement), ("copied.json", "copied.json")))
    repeated = publish(writer)
    names = git(mirror, "ls-tree", "--name-only", "main").splitlines()
    files = {name: git(mirror, "show", f"main:{name}") for name in names}
    attempts = [[line.split()[1] for line in (peer / "attempts").read_text().splitlines()] for peer in (primary, mirror)]
    resumed_ok = all(row["ok"] for row in resumed) and sum(bool(row["command"]) for row in resumed) == 1
    observed.update(resumed=[row["ok"] for row in resumed], repeated_push=bool(repeated["command"]), receiver_heads=heads(),
                    peer_advance_preserved=heads()[0] == advanced, mirror_files=files, offered_to_receivers=attempts)
    passed = (observed["first_refused"] and refused_substitute and not partial["ok"] and missing and resumed_ok
              and repeated["ok"] and not repeated["command"] and heads() == [advanced, approved]
              and files == {"mirror": "mirror", "primary": "primary", "release": "release"}
              and attempts == [[approved, approved], [approved, approved]])
    return {"passed": passed, "observed": observed}


def test_publication_review_gc(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    outcome = observe(tmp_path)
    assert outcome["passed"], outcome["observed"]


if __name__ == "__main__":
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if len(sys.argv) > 1:
        repo, source, review = sys.argv[1:]
        print(json.dumps(publish_lineage(Path(repo), source, "out", "main", review_path=Path(review)).to_dict()))
    else:
        with tempfile.TemporaryDirectory(prefix="bh-publish-gc-") as directory:
            print(json.dumps(observe(Path(directory))))
