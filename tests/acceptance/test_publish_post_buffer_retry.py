"""Replay the harvested postBuffer rewind failure and its handshake and divergence controls."""

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.unbound import publish_lineage

HARVESTED_POST_BUFFER = (
    "error: unable to rewind rpc post data - try increasing http.postBuffer\n"
    "error: RPC failed; curl 65 schannel: server closed abruptly (missing close_notify)\n"
    "send-pack: unexpected disconnect while reading sideband packet\n"
    "fatal: the remote end hung up unexpectedly\n"
    "Everything up-to-date\n"
)
HANDSHAKE_ONLY = (
    "fatal: unable to access 'https://github.com/susyimes/blackhole-agent.git/': "
    "schannel: failed to receive handshake, SSL/TLS connection failed\n"
)


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, encoding="utf-8").strip()


def observe(root, case):
    repo, remote = root / "repo", root / "remote.git"
    git(root, "init", "-qb", "main", str(repo))
    git(root, "init", "--bare", "-q", str(remote))
    git(repo, "config", "user.email", "publish@test.local")
    git(repo, "config", "user.name", "Publish Test")
    git(repo, "config", "core.autocrlf", "false")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "seed")
    seed = git(repo, "rev-parse", "HEAD")
    if case == "mismatch":
        git(repo, "push", str(remote), "main")
        git(repo, "checkout", "--orphan", "diverged")
        (repo / "other.md").write_text("diverged\n", encoding="utf-8")
        git(repo, "add", "other.md")
        git(repo, "commit", "-qm", "diverged")

    pushes = []

    def enlarged(command):
        return any(argument.startswith("http.postBuffer=") for argument in command)

    def runner(command, **kwargs):
        if "push" in command:
            pushes.append(command)
            if case == "post_buffer" and not enlarged(command):
                return subprocess.CompletedProcess(command, 1, "", HARVESTED_POST_BUFFER)
            if case == "handshake":
                return subprocess.CompletedProcess(command, 1, "", HANDSHAKE_ONLY)
        return subprocess.run(command, **kwargs)

    tip = git(repo, "rev-parse", "HEAD")
    result = publish_lineage(repo, tip, str(remote), "main", command_runner=runner)
    landed = git(remote, "for-each-ref", "--format=%(objectname)", "refs/heads/main")
    row = dict(ok=result.ok, push_count=len(pushes))
    if case == "mismatch":
        return dict(row, remote_unchanged=landed == seed, refused="remote-head mismatch" in result.error)
    row.update(enlarged=any(enlarged(command) for command in pushes), remote_matches=landed == tip)
    return dict(row, error=result.error) if case == "post_buffer" else row


def main():
    expected = {
        "post_buffer": dict(ok=True, push_count=2, enlarged=True, remote_matches=True),
        "handshake": dict(ok=False, push_count=1, enlarged=False, remote_matches=False),
        "mismatch": dict(ok=False, push_count=0, remote_unchanged=True, refused=True),
    }
    try:
        with tempfile.TemporaryDirectory(prefix="bh-post-buffer-") as directory:
            root = Path(directory)
            observed = {}
            for case in expected:
                (root / case).mkdir()
                observed[case] = observe(root / case, case)
        passed = all(observed[case][key] == value for case, fields in expected.items() for key, value in fields.items())
    except Exception as error:  # The standalone probe reports an unmet outcome on setup errors.
        observed = {"error": f"{type(error).__name__}: {error}"}
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}, sort_keys=True))


if __name__ == "__main__":
    main()
