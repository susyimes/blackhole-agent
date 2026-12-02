# replay-input: tests/acceptance/test_interrupted_mission_creation.py
"""Resume a real interrupted checkout after two controller restarts and a capacity refusal."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import blackhole_agent
from blackhole_agent.unbound import create_mission


def wake(root):
    from blackhole_agent.unbound import load_mission, run_continuous_loop, save_mission

    def consume(path, **_):
        mission = load_mission(path)
        mission.status = "complete"
        save_mission(path, mission)
        return 0

    return run_continuous_loop(
        repo_path=root / "repo", worktree_parent=root / "trees", kernel="local", max_missions=1,
        worktree_gc=False, mission_runner=consume, interval_waiter=lambda *_: True,
    )


def observe(root):
    repo, temp = root / "repo", root / "tmp"
    repo.mkdir()
    temp.mkdir()
    env = dict(os.environ, TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), HOME=str(root), USERPROFILE=str(root),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, UV_OFFLINE="1")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, env=env, stderr=subprocess.PIPE).decode().strip()

    git("init", "-qb", "main")
    git("config", "extensions.worktreeConfig", "true")
    git("config", "core.autocrlf", "false")
    git("config", "core.eol", "lf")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "probe@example.invalid")
    rows = b"r\n" * 65536
    retained = bytes(1 << 20)
    table = "missing [1].tsv"
    files = {".gitattributes": b"*.tsv text\n*.bin -text\n", table: rows, "note.bin": b"note\0\n", "kept.bin": retained}
    for name, data in files.items():
        (repo / name).write_bytes(data)

    git("add", ".")
    git("commit", "-qm", "initial payload")
    package = Path(blackhole_agent.__file__).resolve().parent
    interrupter = package.parents[1] / "tests/acceptance/test_interrupted_mission_creation.py"
    first = subprocess.run([sys.executable, str(interrupter), str(root), "after"],
                           env=env, capture_output=True, timeout=30)
    if first.returncode != 73:
        return {"passed": False, "observed": {"interruption_exit": first.returncode}}
    branch, location, pinned = json.loads((root / "allocations").read_bytes())
    checkout = Path(location)
    kept = checkout / "kept.bin"
    stamp = kept.stat()
    for name in (table, "note.bin"):
        (checkout / name).unlink()
    Path(git("-C", location, "rev-parse", "--path-format=absolute", "--git-path", "index")).unlink()
    git("worktree", "lock", "--reason", "initializing", location)
    git("-C", location, "config", "--worktree", "core.eol", "crlf")
    (repo / table).write_bytes(b"replacement on main\n")
    git("commit", "-qam", "advance main")

    # Exercise the real published creator process with a fixture-sized policy.
    published = repo / "src/blackhole_agent"
    shutil.copytree(package, published, ignore=shutil.ignore_patterns("__pycache__"))
    with (published / "storage_budget.py").open("a", encoding="utf-8") as policy:
        print(f"\nCAP_BYTES = PREVENTIVE_BYTES = int(Path({str(root / 'cap')!r}).read_text())", file=policy)
    converted = rows.replace(b"\n", b"\r\n")
    remaining = len(converted) + len(files["note.bin"])
    used = sum(p.stat().st_size for tree in (repo, checkout) for p in tree.rglob("*") if p.is_file())
    (root / "cap").write_text(str(used + remaining + 32768))
    pressure = temp / "bh-pressure.bin"
    pressure.write_bytes(bytes(65536))
    state = repo / ".blackhole-agent/unbound"
    mission = state / "missions" / checkout.name
    command = [sys.executable, str(Path(__file__).resolve()), str(root)]
    subprocess.run(command, env=env, check=True, capture_output=True, timeout=40)
    low = json.loads((state / "storage-budget.json").read_bytes())
    room = low["cap_bytes"] - low["bytes_after"]
    state_file = mission / "state.json"
    deferred = not state_file.exists() and not any((checkout / name).exists() for name in (table, "note.bin"))
    pending = json.loads((state / "continuous-loop.json").read_bytes())["creation_id"] == checkout.name
    pressure.unlink()
    subprocess.run(command, env=env, check=True, capture_output=True, timeout=40)
    final = json.loads((state / "storage-budget.json").read_bytes())["expansion"]
    saved = json.loads(state_file.read_bytes()) if state_file.exists() else {}

    def write_times():
        return {p.name: p.stat().st_mtime_ns for p in checkout.iterdir() if p.name in files}

    first_writes = write_times()
    repeated = (bool(saved) and create_mission(repo_path=repo, worktree_parent=checkout.parent,
                                               creation_id=checkout.name) == state_file and write_times() == first_writes)
    registrations = git("worktree", "list", "--porcelain").splitlines()
    event_log = mission / "events.jsonl"
    events = event_log.read_bytes().splitlines() if event_log.exists() else []
    original = (saved.get("branch") == git("-C", location, "rev-parse", "--abbrev-ref", "HEAD") == branch
                and git("-C", location, "rev-parse", "HEAD") == pinned)

    def exact(name, data):
        path = checkout / name
        return path.is_file() and path.read_bytes() == data

    observed = dict(
        refusal=low["expansion"]["reason"], first_quote=low["expansion"]["additional_bytes"], headroom=room,
        deferred=deferred, pending=pending, final_quote=final["additional_bytes"], completed=saved.get("status"),
        original_branch=original, worktrees=sum(line.startswith("worktree ") for line in registrations) - 1,
        created_events=sum(json.loads(e)["event"] == "mission.created" for e in events), duplicate_reused=repeated,
        clean=not git("-C", location, "status", "--porcelain"), table_exact=exact(table, converted),
        note_exact=exact("note.bin", files["note.bin"]), retained=exact("kept.bin", retained)
        and kept.stat().st_mtime_ns == stamp.st_mtime_ns and kept.stat().st_ino == stamp.st_ino,
    )
    passed = (len(rows) + len(files["note.bin"]) < room < remaining and deferred and pending
              and observed["refusal"] == "would_cross_cap"
              and observed["first_quote"] == observed["final_quote"] == remaining
              and observed["completed"] == "complete" and observed["worktrees"] == observed["created_events"] == 1
              and all(observed[k] for k in ("original_branch", "clean", "table_exact", "note_exact", "retained",
                                            "duplicate_reused")))
    return {"passed": passed, "observed": observed}


def test_checkout_recovery_headroom(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 2:
        raise SystemExit(wake(Path(sys.argv[1])))
    with tempfile.TemporaryDirectory(prefix="checkout-headroom-") as scratch:
        print(json.dumps(observe(Path(scratch))))
