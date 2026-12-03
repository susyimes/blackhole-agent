"""Finish resolving a failed three-way patch after its checkout and object store are gone."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blackhole_agent import github_growth as growth
from blackhole_agent.kernels.run_receipt import KernelExitError


def git(repo, *args, check=True, **options):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=20, check=check, **options)


def exercise(root):
    peer, review, output = (root / name for name in ("independent clone", "review", "receipts"))
    project = "editor files"
    text, binary, private, note = (
        f"{project}/{name}" for name in ("draft.txt", "image [1].bin", "credentials.json", "note")
    )
    incoming = {text: b"incoming\n", binary: b"\xff\x00incoming", private: b"private incoming fixture"}
    with TemporaryDirectory(dir=root) as temporary:
        worker = Path(temporary)
        git(worker, "init", "-qb", "main")
        (worker / project).mkdir()
        (worker / ".gitattributes").write_bytes(b"* -text\n")
        for name in (text, private):
            (worker / name).write_bytes(b"original\n")
        git(worker, "add", ".")
        git(worker, "commit", "-qm", "upstream base")
        for name, data in incoming.items():
            (worker / name).write_bytes(data)
        git(worker, "add", ".")
        incoming_patch = git(worker, "diff", "--cached", "--binary", "--full-index").stdout
        secret_oid = git(worker, "rev-parse", ":" + private).stdout.decode().strip()
        for name in incoming:
            (worker / name).write_bytes(b"local\n")
        git(worker, "commit", "-qam", "local edits")
        base = git(worker, "rev-parse", "HEAD").stdout.strip()
        git(root, "clone", "-q", "--no-local", str(worker), str(peer))
        git(peer, "sparse-checkout", "set", "--cone", "reference")
        (peer / "operator.txt").write_bytes(b"keep")

        def apply_patch(command, **options):
            if command[0] == "git":
                return subprocess.run(command, **options)
            failed = git(options["cwd"], "apply", "--3way", "-", input=incoming_patch, check=False)
            (worker / text).write_bytes(b"partial resolution\n")
            (worker / note).write_bytes(b"staged note\n")
            git(worker, "add", note)
            (worker / note).write_bytes(b"working note\n")
            return subprocess.CompletedProcess(command, failed.returncode, "", failed.stderr.decode(errors="replace"))

        plan = growth.build_self_evolution_plan({}, repo_path=worker / project, force=True)
        with patch("shutil.which", return_value=sys.executable), growth.console.capture():
            try:
                growth.run_self_evolution_grok(plan, output_dir=output, model="fixture", command_runner=apply_patch)
            except KernelExitError:
                pass  # Inspect the durable receipt and real Git state after the failed command.
        receipt = json.loads((output / "latest-grok-run.json").read_bytes())
        capture = receipt["edit_recovery"]
        expected_index = git(worker, "ls-files", "--stage", "-z", "--", ".", ":(exclude)" + private).stdout
        original_stages = git(worker, "ls-files", "-u", "-z", "--", text, binary).stdout.count(b"\0")

    if archive := capture.get("conflict_archive"):
        standalone = root / "saved edits.pyz"
        shutil.copyfile(output / archive, standalone)
        subprocess.run([sys.executable, "-I", str(standalone), str(review), str(peer)], cwd=root,
                       capture_output=True, check=True, timeout=30)
    else:
        git(peer, "worktree", "add", "--detach", str(review), base.decode())
        git(review, "sparse-checkout", "disable")
        for field, flags in (("patch", []), ("staged_patch", ["--cached"])):
            if name := capture.get(field):
                git(review, "apply", *flags, str(output / name))
    restored = git(review, "ls-files", "--stage", "-z", "--", ".", ":(exclude)" + private).stdout
    stages = git(review, "ls-files", "-u", "-z").stdout.count(b"\0")
    manual = (review / text).read_bytes() == b"partial resolution\n"
    separate = (git(review, "show", ":" + note).stdout == b"staged note\n"
                and (review / note).read_bytes() == b"working note\n")
    take_incoming = git(review, "checkout", "--theirs", "--", text, binary, check=False)
    git(review, "add", "--", text, binary)
    commit = git(review, "commit", "-qm", "resolve incoming patch", check=False)
    checks = {
        "original_removed": not worker.exists(), "index_matches": restored == expected_index,
        "hand_edit_restored": manual, "note_restored": separate,
        "resolution_committed": take_incoming.returncode == commit.returncode == 0
        and git(review, "rev-parse", "HEAD^").stdout.strip() == base
        and all(git(review, "show", "HEAD:" + name).stdout == incoming[name] for name in (text, binary)),
        "private_blob_absent": git(peer, "cat-file", "-e", secret_oid, check=False).returncode != 0,
        "peer_preserved": git(peer, "rev-parse", "HEAD").stdout.strip() == base
        and git(peer, "status", "--porcelain").stdout.strip() == b"?? operator.txt"
        and (peer / "operator.txt").read_bytes() == b"keep" and not (peer / project).exists(),
    }
    return {"passed": receipt["returncode"] == 1 and original_stages == stages == 5 and all(checks.values()),
            "observed": {"failed_command_exit": receipt["returncode"], "original_stages": original_stages,
                         "recovered_stages": stages, **checks}}


def observe(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="Probe", GIT_COMMITTER_NAME="Probe",
               GIT_AUTHOR_EMAIL="probe@example.invalid", GIT_COMMITTER_EMAIL="probe@example.invalid")
    with patch.dict(os.environ, env, clear=True):
        try:
            return exercise(root)
        except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            return {"passed": False, "observed": {"error": str(error), "stderr": str(getattr(error, "stderr", ""))}}


def test_failed_patch_conflicts(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
