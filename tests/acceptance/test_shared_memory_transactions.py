"""Independent clients record notes and compete to claim a pending handoff."""

import json
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from blackhole_agent.local_memory import LocalMemoryStore, MemoryPrivacyError


def client(root, namespace, label):
    store = LocalMemoryStore(root, namespace=namespace)
    revision = store.execute("list").get("revision", 0)
    print(revision, flush=True)
    input()
    written = 0
    try:
        if namespace == "writers":
            for number in range(10):
                reply = store.execute("write", key=f"{label}.{number}", value=label)
                if reply.get("status") != "written":
                    return {"written": written, "error": "unacknowledged"}
                written += 1
            return {"written": written}
        return store.execute("apply", expected_revision=revision, changes={
            "pending": None, "owner": {"value": label}, f"receipt.{label}": {"value": label, "tags": ["handoff"]},
        })
    except (TypeError, ValueError, OSError) as error:
        return {"written": written, "error": type(error).__name__}


def race(root, namespace, labels):
    with ExitStack() as stack:
        processes = [stack.enter_context(subprocess.Popen(
            [sys.executable, __file__, str(root), namespace, label],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )) for label in labels]
        for process in processes:
            stack.callback(process.kill)
        revisions = [int(process.stdout.readline()) for process in processes]
        for process in processes:
            process.stdin.write("\n")
            process.stdin.flush()
        replies = [json.loads(process.communicate(timeout=20)[0]) for process in processes]
        return revisions, replies


def observe(root):
    writers = LocalMemoryStore(root, namespace="writers")
    writers.write("seed", "a" * 240_000)
    labels = ["north", "south", "east", "west"]
    _, writes = race(root, "writers", labels)
    expected = {f"{label}.{i}": label for label in labels for i in range(10)}
    try:
        visible = {entry.key: entry.value for entry in writers.list() if entry.key != "seed"}
    except ValueError:
        visible = {}
    acknowledged = sum(reply["written"] for reply in writes)

    stamp = "2025-01-01T00:00:00Z"
    entries = {key: dict(key=key, value="queued", tags=[], created_at=stamp, updated_at=stamp)
               for key in ("pending", "owner")}
    path = root / "handoff.json"
    path.write_text(json.dumps(dict(schema_version=1, namespace="handoff", entries=entries)), encoding="utf-8")
    revisions, replies = race(root, "handoff", labels[:2])
    reader = LocalMemoryStore(root, namespace="handoff")
    snapshot = reader.execute("list")
    notes = {entry["key"]: entry for entry in snapshot["entries"]}
    statuses = [reply.get("status") or reply.get("error") or "unknown" for reply in replies]
    winners = [label for label, status in zip(labels, statuses) if status == "applied"]
    winner = winners[0] if len(winners) == 1 else ""
    complete = (set(notes) == {"owner", f"receipt.{winner}"} and notes["owner"]["value"] == winner
                and notes["owner"]["created_at"] == stamp and notes[f"receipt.{winner}"]["value"] == winner
                and notes[f"receipt.{winner}"]["tags"] == ["handoff"])
    before = path.read_bytes()
    refused = False
    try:
        reader.execute("apply", expected_revision=snapshot.get("revision", 0), changes={
            "owner": None, "private": {"value": "Contact person@example.com"},
        })
    except MemoryPrivacyError:
        refused = True
    except (TypeError, ValueError):
        pass
    rollback = refused and before == path.read_bytes()
    passed = (acknowledged == 40 and visible == expected and revisions == [0, 0]
              and sorted(statuses) == ["applied", "conflict"] and complete and rollback
              and snapshot.get("revision") == 1 and all(reply.get("revision") == 1 for reply in replies))
    return {"passed": passed, "observed": {
        "acknowledged": acknowledged, "visible": len(visible),
        "writer_errors": [r["error"] for r in writes if "error" in r],
        "claim_results": statuses, "revision": snapshot.get("revision"), "owner": notes.get("owner", {}).get("value"),
        "complete_handoff": complete, "privacy_rollback": rollback,
    }}


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(json.dumps(client(Path(sys.argv[1]), *sys.argv[2:])))
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
