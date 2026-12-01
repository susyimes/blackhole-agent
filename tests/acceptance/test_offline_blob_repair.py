"""Start a pinned mission using only surviving files in a different checkout."""

import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from blackhole_agent import storage_budget
from blackhole_agent.unbound import app, create_mission, load_mission


def observe(root):
    repo, donor, missions = (root / name for name in ("controller", "surviving copy", "missions"))
    repo.mkdir()

    def git(*args, data=None):
        return subprocess.check_output(["git", *args], cwd=repo, input=data, stderr=subprocess.PIPE).decode().strip()

    git("init", "-qb", "main")
    git("config", "user.name", "Probe")
    git("config", "user.email", "probe@example.invalid")
    git("commit", "--allow-empty", "-qm", "controller")
    main = git("rev-parse", "HEAD")
    git("switch", "-qc", "invoices")
    invoice, note, held = "发票.bin", "note.txt", "held.bin"
    contents = {invoice: b"invoice\x00\xff", note: b"first\n$Id$\nlast\n", held: b"approved\x00"}
    (repo / ".gitattributes").write_bytes(b"*.bin -text\n*.txt text eol=crlf ident\n")
    for name, data in contents.items():
        (repo / name).write_bytes(data)
    git("add", ".")
    git("commit", "-qm", "original filenames")
    git("worktree", "add", "--quiet", "--detach", str(donor))
    git("mv", "--", invoice, "renamed.bin")
    (repo / "duplicate.bin").write_bytes(contents[invoice])
    git("add", "duplicate.bin")
    git("commit", "-qm", "requested release")
    pinned = git("rev-parse", "HEAD")
    oids = {name: git("hash-object", "--stdin", data=data) for name, data in contents.items()}
    git("switch", "--quiet", "main")
    filter_marker = root / "external-clean-called"
    (repo / ".git/info/attributes").write_bytes(b"held.bin filter=probe\n")
    git("config", "filter.probe.clean", f"touch {shlex.quote(filter_marker.as_posix())} && cat")
    edited = b"operator edit, still pending"
    (donor / held).write_bytes(edited)
    (donor / "untracked.bin").write_bytes(contents[held])
    note_checkout = (donor / note).read_bytes()
    for oid in oids.values():
        blob = repo / ".git/objects" / oid[:2] / oid[2:]
        blob.chmod(0o600)
        blob.unlink()

    def available(oid):
        return subprocess.run(["git", "cat-file", "-e", oid], cwd=repo, capture_output=True).returncode == 0

    def repair():
        result = CliRunner().invoke(app, repair_args)
        try:
            return result.exit_code, json.loads(result.stdout)
        except ValueError:  # Older CLIs print usage. Still observe what Git and mission admission actually do.
            return result.exit_code, {}

    def start():
        try:
            state = create_mission(repo_path=repo, target_branch=pinned, worktree_parent=missions,
                                   goal="Read release invoices", done_when="The invoice files are readable")
            return Path(load_mission(state).workspace_path), ""
        except storage_budget.StorageBudgetRefusal as exc:
            return None, exc.reason

    def originals():
        return (git("show-ref", "--head"), git("-C", str(donor), "rev-parse", "HEAD"),
                *(Path(git("-C", str(path), "rev-parse", "--path-format=absolute", "--git-path", "index")).read_bytes()
                  for path in (repo, donor)))

    with patch.multiple(storage_budget, LOADED_CONTROLLER_SHA=main, discover_attributable_roots=lambda **_: []):
        initial = start()[1]
        receipt = json.loads((repo / ".blackhole-agent/unbound/storage-budget.json").read_bytes())
        command = receipt["expansion"].get("repair_command", [])
        expected = ["repair-checkout-blobs", pinned, "--repo-path", str(repo)]
        repair_args = command[1:] if command else expected
        original = originals()
        partial, partial_report = repair()
        recovered = sorted(name for name, oid in oids.items() if available(oid))
        refused = start()[1]
        still_closed = not missions.exists() and not git("branch", "--list", "unbound/*")
        edited_oid = git("hash-object", "--stdin", data=edited)
        edit_intact = (donor / held).read_bytes() == edited and not available(edited_oid)
        (donor / held).write_bytes(contents[held])
        complete, complete_report = repair()
        repeated, final_report = repair()
        intact = original == originals() and (donor / "untracked.bin").read_bytes() == contents[held]
        no_filter = not filter_marker.exists()
        workspace, last_refusal = start()
    files = {"renamed.bin": contents[invoice], "duplicate.bin": contents[invoice],
             held: contents[held], note: note_checkout}
    matched = sorted(name for name, data in files.items() if workspace and (workspace / name).is_file()
                     and (workspace / name).read_bytes() == data)
    exact = bool(workspace and git("-C", str(workspace), "rev-parse", "HEAD") == pinned)
    converted = b"\r\n" in note_checkout and oids[note].encode() in note_checkout
    remaining = partial_report.get("unavailable_blobs")
    reports_match = (command == ["blackhole-unbound", *expected] and remaining == {held: oids[held]}
                     and set(complete_report.get("recovered", {})) == {oids[held]}
                     and final_report.get("recovered") == {} and final_report.get("unavailable_blobs") == {})
    observed = dict(initial=initial, partial_exit=partial, restored_first=recovered, remaining_refusal=refused,
                    still_closed=still_closed, donor_edit_intact=edit_intact, final_exits=[complete, repeated],
                    refs_and_indexes_intact=intact, checkout_matches=matched, pinned_head=exact,
                    converted_text=converted, external_filter_called=not no_filter, reports_match=reports_match,
                    last_refusal=last_refusal, object_format=git("rev-parse", "--show-object-format"))
    passed = (initial == refused == "checkout_size_unknown" and partial == 1 and recovered == sorted([invoice, note])
              and still_closed and edit_intact and complete == repeated == 0 and intact and exact and converted
              and matched == sorted(files) and no_filter and reports_match)
    return {"passed": passed, "observed": observed}


def verdict():
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("GIT_") or key == "GIT_DEFAULT_HASH"}
    with tempfile.TemporaryDirectory(prefix="offline-repair-") as folder:
        environment.update(TEMP=folder, TMP=folder, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                           GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", UV_OFFLINE="1")
        with patch.dict(os.environ, environment, clear=True):
            return observe(Path(folder))


def test_offline_blob_repair():
    result = verdict()
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    print(json.dumps(verdict()))
