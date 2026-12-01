"""Replay clean Git siblings, including independent receiving branches."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.unbound import publish_lineage


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, encoding="utf-8").strip()


def commit(repo, parent, filename, body):
    git(repo, "switch", "--detach", parent)
    path = repo / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body + "\n", encoding="utf-8")
    git(repo, "add", "--", filename)
    git(repo, "commit", "-qm", body)
    return git(repo, "rev-parse", "HEAD")


def observe(root):
    repo = root / "writer"
    git(root, "init", "-qb", "main", str(repo))
    git(repo, "config", "user.email", "pub@test.local")
    git(repo, "config", "user.name", "Pub Test")
    git(repo, "commit", "--allow-empty", "-qm", "seed")
    seed = git(repo, "rev-parse", "HEAD")
    release = commit(repo, seed, "release.txt", "reviewed release")
    unrelated = git(repo, "commit-tree", f"{seed}^{{tree}}", "-m", "unrelated root")
    primary = commit(repo, seed, "primary.txt", "primary edit")
    mirror = commit(repo, seed, "mirror.txt", "mirror edit")
    ahead = commit(repo, release, "primary.txt", "primary edit after delivery")
    conflict = commit(repo, seed, "primary.txt", "conflicting mirror edit")
    protected = commit(repo, seed, "governance/fixture.json", "{}")
    cases = {
        "single": ((primary,), {"primary.txt", "release.txt"}),
        "independent": ((primary, mirror), {"primary.txt", "mirror.txt", "release.txt"}),
        "already_delivered": ((ahead, mirror), {"primary.txt", "mirror.txt", "release.txt"}),
        "conflict": ((primary, conflict), set()),
        "unrelated": ((primary, unrelated), set()),
        "protected": ((primary, protected), set()),
    }
    observed = {}
    for name, (heads, files) in cases.items():
        peers = [root / f"{name}-{i}.git" for i in range(len(heads))]
        for peer, head in zip(peers, heads):
            git(root, "init", "--bare", "-q", str(peer))
            git(peer, "config", "receive.denyNonFastForwards", "true")
            git(repo, "push", str(peer), f"{head}:refs/heads/main")
        git(repo, "remote", "add", name, str(peers[0]))
        for peer in peers:
            git(repo, "remote", "set-url", "--add", "--push", name, str(peer))

        review = root / f"{name}.json"
        result = publish_lineage(repo, release, name, "main", review_path=review)
        landed = [git(peer, "rev-parse", "main") for peer in peers]
        if files and result.ok:
            tree = {path: git(peers[0], "show", f"main:{path}")
                    for path in git(peers[0], "ls-tree", "--name-only", "main").splitlines()}
            expected = dict.fromkeys(files, "reviewed release")
            expected["primary.txt"] = "primary edit after delivery" if name == "already_delivered" else "primary edit"
            if "mirror.txt" in files:
                expected["mirror.txt"] = "mirror edit"
            preserved = [git(peers[0], "merge-base", head, landed[0]) == head for head in (*heads, release)]
            repeated = publish_lineage(repo, release, name, "main", review_path=review)
            met = len(set(landed)) == 1 and tree == expected and all(preserved) and repeated.ok and not repeated.command
        else:
            tree, preserved = {}, []
            refusal = "protected path" if name == "protected" else "remote-head mismatch"
            met = not files and not result.ok and tuple(landed) == heads and refusal in result.error.lower()
        observed[name] = dict(met=bool(met), error=result.error, files=tree,
                              preserved=preserved, shared_tip=len(set(landed)) == 1, unchanged=tuple(landed) == heads)
    return {"passed": all(row["met"] for row in observed.values()), "observed": observed}


if __name__ == "__main__":
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    with tempfile.TemporaryDirectory(prefix="bh-sibling-") as directory:
        print(json.dumps(observe(Path(directory))))
