"""A second Git writer changes the release ref as receive-pack opens."""

import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.publication_resilience import apply_publication_failure
from blackhole_agent.unbound import publish_lineage


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()


def observe(root):
    writer, primary, secondary = (root / name for name in ("writer", "primary.git", "secondary.git"))
    git(root, "init", "-qb", "main", str(writer))
    git(writer, "config", "user.name", "Release fixture")
    git(writer, "config", "user.email", "release@example.invalid")
    commits = {}
    for label in ("seed", "reviewed", "peer", "release"):
        (writer / "edition").write_text(label, encoding="ascii")
        git(writer, "add", "edition")
        git(writer, "commit", "-qm", label)
        commits[label] = git(writer, "rev-parse", "HEAD")

    # Run the competing ref transaction before the server advertises its refs.
    # The publisher and receive-pack then exchange the ordinary Git protocol.
    hook = root / "serve release.sh"
    hook.write_bytes(b'if test -f "$1/drop"; then\n  mv "$1/drop" "$1/dropped"\n'
                     b'  echo "fatal: Empty reply from server" >&2\n  exit 1\nfi\n'
                     b'if test -f "$1/edit"; then\n'
                     b'  read -r repo < "$1/peer-repo" || exit 1\n'
                     b'  git --git-dir="$repo" update-ref --stdin < "$1/edit" >&2 || exit 1\n'
                     b'  mv "$1/edit" "$1/applied" || exit 1\nfi\nexec git-receive-pack "$@"\n')
    for dest in (primary, secondary):
        git(root, "clone", "--bare", "--no-local", "-q", str(writer), str(dest))
        git(dest, "config", "receive.denyNonFastForwards", "true")
    for remote in ("single", "both"):
        git(writer, "remote", "add", remote, primary.as_posix())
        git(writer, "config", f"remote.{remote}.receivepack", f"sh {shlex.quote(hook.as_posix())}")
    for dest in (primary, secondary):
        git(writer, "remote", "set-url", "--add", "--push", "both", dest.as_posix())

    def edition(dest, ref):
        if not git(dest, "for-each-ref", "--format=%(objectname)", ref):
            return "absent"
        return git(dest, "show", f"{ref}:edition")

    def publish(case, starts, expected, *, change=None, on_receive=None, interrupt=False, move_source=False, success=False):
        ref = f"refs/heads/{case}"
        destinations = (primary, secondary)[:len(starts)]
        for dest, initial in zip(destinations, starts):
            (dest / "edit").unlink(missing_ok=True)
            if initial != "absent":
                git(dest, "update-ref", ref, commits[initial])
        if interrupt:
            (primary / "drop").touch()
        if change:
            dest, value = change
            trigger = on_receive or dest
            transaction = f"delete {ref}" if value == "absent" else f"update {ref} {commits[value]}"
            (trigger / "peer-repo").write_bytes((dest.as_posix() + "\n").encode("utf-8"))
            (trigger / "edit").write_bytes((transaction + "\n").encode("ascii"))
        source = commits["release"]
        if move_source:
            source = "release-source"
            git(writer, "branch", source, commits["release"])

        def transport(command, **kwargs):
            if move_source and "push" in command:
                git(writer, "update-ref", f"refs/heads/{source}", commits["seed"])
            return subprocess.run(command, **kwargs)

        result = publish_lineage(writer, source, "single" if len(starts) == 1 else "both",
                                 case, command_runner=transport)
        editions = [edition(dest, ref) for dest in destinations]
        row = {"editions": editions, "published": result.ok}
        if change:
            row["peer_edit_applied"] = not (trigger / "edit").exists()
        if interrupt:
            row["interrupted"] = (primary / "dropped").is_file()
        if not result.ok:
            pending = {"pending_publish_ref": commits["release"]}
            apply_publication_failure(pending, result.error)
            row["retry_pending"] = bool(pending["pending_publish_ref"])
        if move_source:
            row["local_source"] = edition(writer, f"refs/heads/{source}")
        met = (editions == expected and result.ok == success and row.get("peer_edit_applied", True)
               and (not success or result.remote_after == commits["release"])
               and not row.get("retry_pending") and (not interrupt or row["interrupted"])
               and (not move_source or row["local_source"] == "seed"))
        return met, row

    cases = {
        name: publish(name, [start], [value], change=(primary, value))
        for name, start, value in (("rewound", "reviewed", "seed"), ("advanced", "reviewed", "peer"),
                                   ("deleted", "reviewed", "absent"), ("created", "absent", "peer"))
    }
    cases["mirror_race"] = publish("mirror-race", ["seed", "reviewed"], ["release", "seed"],
                                   change=(secondary, "seed"))
    cases["primary_race"] = publish("primary-race", ["reviewed", "seed"], ["seed", "seed"],
                                    change=(primary, "seed"))
    cases["late_edit"] = publish("late-edit", ["seed", "reviewed"], ["peer", "release"],
                                 change=(primary, "peer"), on_receive=secondary)
    cases["interrupted"] = publish("interrupted", ["reviewed"], ["seed"], change=(primary, "seed"), interrupt=True)
    cases["moving_source"] = publish("moving-source", ["seed", "reviewed"], ["release", "release"],
                                     move_source=True, success=True)
    cases["same_delivery"] = publish("same-delivery", ["reviewed"], ["release"],
                                     change=(primary, "release"), success=True)
    return {"passed": all(met for met, _ in cases.values()), "observed": {k: row for k, (_, row) in cases.items()}}


def test_publication_preserves_concurrent_edits(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    with tempfile.TemporaryDirectory(prefix="release publication ") as directory:
        print(json.dumps(observe(Path(directory))))
