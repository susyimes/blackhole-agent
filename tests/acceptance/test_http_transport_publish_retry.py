"""Replay harvested HTTP transport failures against real Git receiving branches."""

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.unbound import publish_lineage


ACCESS_ERROR = "fatal: unable to access 'https://github.com/susyimes/blackhole-agent.git/': "
EMPTY_REPLY = ACCESS_ERROR + "Empty reply from server\n"
CONNECT = ACCESS_ERROR + "Failed to connect to github.com port 443 after 21097 ms: Could not connect to server\n"
DNS = ACCESS_ERROR + "Could not resolve host: github.com\n"
UNRELATED = "fatal: repository not found\n"


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def observe(root):
    writer = root / "writer"
    git(root, "init", "-qb", "main", str(writer))
    git(writer, "config", "user.email", "publish@test.local")
    git(writer, "config", "user.name", "Publish Test")
    (writer / "README.md").write_text("seed\n", encoding="ascii")
    git(writer, "add", "README.md")
    git(writer, "commit", "-qm", "seed")
    seed = git(writer, "rev-parse", "HEAD")
    git(writer, "switch", "--orphan", "diverged")
    (writer / "other.md").write_text("independent history\n", encoding="ascii")
    git(writer, "add", "other.md")
    git(writer, "commit", "-qm", "independent history")
    diverged = git(writer, "rev-parse", "HEAD")

    def exercise(name, diagnostic):
        receiver = root / f"{name}.git"
        git(root, "init", "--bare", "-q", str(receiver))
        if name == "mismatch":
            git(writer, "push", str(receiver), f"{seed}:refs/heads/{name}")
        pushes = []
        lookups = 0

        def transport(command, **kwargs):
            nonlocal lookups
            if "ls-remote" in command:
                lookups += 1
                if name == "unrelated_lookup" or (name == "lookup" and lookups == 1):
                    return subprocess.CompletedProcess(command, 1, "", diagnostic)
            if "push" in command:
                pushes.append(command)
                first_abort = name in {"empty_reply", "connect", "dns"} and len(pushes) == 1
                if first_abort or name == "second_abort":
                    return subprocess.CompletedProcess(command, 1, "", diagnostic)
            return subprocess.run(command, **kwargs)

        target = diverged if name == "mismatch" else seed
        result = publish_lineage(writer, target, str(receiver), name, command_runner=transport)
        head = git(receiver, "for-each-ref", "--format=%(objectname)", f"refs/heads/{name}")
        return dict(ok=result.ok, error=result.error, commit_sha=target, push_count=len(pushes), lookup_count=lookups,
                    same_command=len(pushes) == 2 and pushes[0] == pushes[1],
                    enlarged=any(arg.startswith("http.postBuffer=") for cmd in pushes for arg in cmd),
                    remote_matches=head == target, remote_unchanged=head == (seed if name == "mismatch" else ""),
                    refused="remote-head mismatch" in result.error)

    recovered = dict(ok=True, push_count=2, same_command=True, enlarged=False, remote_matches=True)
    cases = {
        "empty_reply": (EMPTY_REPLY, recovered), "connect": (CONNECT, recovered), "dns": (DNS, recovered),
        "lookup": (EMPTY_REPLY, dict(ok=True, lookup_count=3, push_count=1, enlarged=False, remote_matches=True)),
        "second_abort": (EMPTY_REPLY, dict(ok=False, push_count=2, enlarged=False, remote_matches=False)),
        "mismatch": ("", dict(ok=False, push_count=0, remote_unchanged=True, refused=True)),
        "unrelated_lookup": (UNRELATED, dict(ok=False, lookup_count=1, push_count=0)),
    }
    rows = {name: exercise(name, diagnostic) for name, (diagnostic, _) in cases.items()}
    passed = all(rows[name][field] == value for name, (_, expected) in cases.items() for field, value in expected.items())
    return {"passed": passed, "observed": rows}


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="http-publication-") as directory:
            outcome = observe(Path(directory))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        outcome = {"passed": False, "observed": {"error": str(error)}}
    print(json.dumps(outcome, sort_keys=True))
