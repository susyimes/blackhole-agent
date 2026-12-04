"""Poll a disconnected Git mirror through the CLI while its branch is merged and rewritten."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory


def observe(root: Path) -> dict:
    mirror, reports = root / "mirror.git", root / "digests"
    repo, ref = "example/instrument", "refs/heads/main"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
               GIT_AUTHOR_NAME="Mirror", GIT_AUTHOR_EMAIL="mirror@example.org",
               GIT_COMMITTER_NAME="Mirror", GIT_COMMITTER_EMAIL="mirror@example.org",
               GIT_AUTHOR_DATE="2021-01-01T00:00:00Z", GIT_COMMITTER_DATE="2021-01-01T00:00:00Z")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, env=env, input=b"", stderr=subprocess.PIPE).decode().strip()

    git("init", "--bare", "-b", "main", str(mirror))
    git_dir = f"--git-dir={mirror}"
    tree = git(git_dir, "mktree")
    subjects = {}

    def commit(subject, *parents):
        links = [arg for parent in parents for arg in ("-p", parent)]
        oid = git(git_dir, "commit-tree", tree, *links, "-m", subject)
        subjects[oid] = subject
        return oid

    def point(oid):
        git(git_dir, "update-ref", ref, oid)

    # Each poll gets a new process. Record attempted network access, including an attempted fallback.
    runner = """import runpy, sys
from pathlib import Path
def audit(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        Path('network-attempt').touch()
        raise RuntimeError('offline')
sys.addaudithook(audit)
runpy.run_module('blackhole_agent.github_growth', run_name='__main__')
"""
    pages, diagnostics = [], []

    def poll():
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", runner, "--repos", repo, "--git-mirror", str(mirror),
             "--max-events-per-repo", "2", "--output-dir", str(reports), "--repo-path", str(root)],
            cwd=root, env=env, capture_output=True, timeout=20,
        )
        if result.returncode:
            message = result.stderr.decode("utf-8", "replace").splitlines()
            diagnostics.append({"exit": result.returncode, "message": next(
                (line.strip("│ ") for line in reversed(message) if any(c.isalpha() for c in line)), "")})
            return None
        digest = json.loads((reports / "latest.json").read_bytes())
        pages.append(digest)
        return digest

    ancestor = commit("Before monitoring")
    anchor = commit("Start here", ancestor)
    point(anchor)
    if not poll():
        return {"passed": False, "observed": {"published_digests": len(pages), "cli": diagnostics}}
    left = commit("Calibrate sensors", anchor)
    right = commit("Read the second channel", anchor)
    merge = commit("Combine both channels", left, right)
    point(merge)
    poll()
    replacement = commit("Correct the sampling interval", anchor)
    point(replacement)  # The unfinished page must still come from the merge.
    poll()
    poll()
    point(left)  # Reintroducing a commit already published on the other history.
    poll()
    before_retry = {p.name: p.read_bytes() for p in reports.iterdir() if p.is_file()}
    poll()
    quiet = before_retry == {p.name: p.read_bytes() for p in reports.iterdir() if p.is_file()}
    digests = [json.loads(p.read_bytes()) for p in reports.glob("github-growth-digest-*.json")]
    items = [i for d in digests for i in d["items"]]
    urls = Counter(i["source_url"] for i in items)
    wanted = [anchor, left, right, merge, replacement]
    expected = {f"https://github.com/{repo}/commit/{oid}": f"{repo}: {subjects[oid]}" for oid in wanted}
    ranges = [(s.get("change"), s.get("before"), s.get("head"), s.get("complete"))
              for s in (d.get("source", {}) for d in pages[:5])]
    expected_ranges = [("initial", None, anchor, True), ("fast_forward", anchor, merge, False),
                       ("fast_forward", anchor, merge, True), ("rewrite", merge, replacement, True),
                       ("rewrite", replacement, left, True)]
    memory = json.loads((reports / "memory.json").read_bytes())
    learned = Counter(url for lesson in memory["lessons"] for url in lesson["evidence_urls"])
    page_commits = [{i["source_url"].rsplit("/", 1)[-1] for i in d["items"]} for d in pages[:5]]
    observed = {"subjects": [i["summary"] for i in items], "items_per_page": [len(d["items"]) for d in pages[:5]],
                "ranges": ranges, "unique_lessons": len(learned), "quiet_retry": quiet,
                "network_attempt": (root / "network-attempt").exists(), "cli_errors": diagnostics}
    passed = (not diagnostics and not observed["network_attempt"] and quiet and len(digests) == 5
              and ranges == expected_ranges and observed["items_per_page"] == [1, 2, 1, 1, 0]
              and page_commits[0] == {anchor} and page_commits[1] | page_commits[2] == {left, right, merge}
              and page_commits[3] == {replacement} and all(d["source"]["ref"] == ref for d in pages)
              and urls == learned == Counter(expected.keys())
              and all(i["event_kind"] == "GitCommit" and i["summary"] == expected[i["source_url"]] for i in items)
              and git(git_dir, "for-each-ref", "--format=%(refname) %(objectname)") == f"{ref} {left}")
    return {"passed": passed, "observed": observed}


def test_git_mirror_intake(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        try:
            result = observe(Path(directory))
        except Exception as error:
            result = {"passed": False, "observed": {"error": str(error)}}
        print(json.dumps(result))
