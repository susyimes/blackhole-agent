"""Publish one poll under its cursor lock. Prepared files stay on their destination volumes."""

import hashlib
import json
import os
from collections.abc import Iterator
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from blackhole_agent.file_guard import atomic_write_json, replace_file


def next_digest_archive(output_dir: Path, timestamp: str) -> tuple[Path, str]:
    """Keep earlier archives when the wall clock repeats during a retry."""
    for sequence in count(1):
        suffix = "" if sequence == 1 else f"_{sequence:04d}"
        path = output_dir / f"github-growth-digest-{timestamp}{suffix}.json"
        if not os.path.lexists(path) and not os.path.lexists(path.with_suffix(".md")):
            return path, suffix


def _read_digest(path: Path) -> dict:
    try:
        digest = json.loads(path.read_bytes())
        if not isinstance(digest, dict) or not isinstance(digest.get("digest_id"), str) or not digest["digest_id"]:
            raise ValueError("missing digest ID")
        for key, element in (("repositories", str), ("items", dict), ("proposals", dict)):
            if not isinstance(digest.get(key), list) or not all(isinstance(row, element) for row in digest[key]):
                raise ValueError(f"invalid {key}")
        stamp = digest.get("generated_at")
        if not isinstance(stamp, str):
            raise ValueError("missing publication time")
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return digest
    except ValueError as exc:
        raise ValueError(f"Invalid archived digest {path.name}: {exc}") from exc


def published_memory_history(directory: Path) -> Iterator[dict]:
    """Follow the last publication back to its memory reset. Older unlinked archives use UTC order."""
    paths: dict[str, Path] = {}
    parents: dict[str, str | None] = {}
    legacy = []
    for path in directory.glob("github-growth-digest-*.json"):
        row = _read_digest(path)
        ident = row["digest_id"]
        if ident in paths:
            if row != _read_digest(paths[ident]):
                raise ValueError(f"Conflicting copies of digest {ident}")
            continue
        paths[ident] = path
        if "memory_parent_digest_id" in row:
            parent = row["memory_parent_digest_id"]
            if parent is not None and (not isinstance(parent, str) or not parent):
                raise ValueError(f"Invalid memory parent in {path.name}")
            parents[ident] = parent
        else:
            stamp = datetime.fromisoformat(row["generated_at"].replace("Z", "+00:00"))
            suffix = ident.rpartition("_")[2]
            legacy.append((stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc),
                           int(suffix) if suffix.isdecimal() else 0, ident))
    if not paths:
        raise ValueError("No published growth digests found")
    ordered = [ident for _, _, ident in sorted(legacy)]
    latest = directory / "latest.json"
    if latest.exists():
        row = _read_digest(latest)
        tip = row["digest_id"]
        if tip not in paths or _read_digest(paths[tip]) != row:
            raise ValueError("latest.json does not match its archived digest")
    elif parents:
        tips = parents.keys() - set(parents.values())
        if len(tips) != 1:
            raise ValueError("Restore latest.json to identify the current memory history")
        tip = tips.pop()
    else:
        tip = ordered[-1]

    lineage = []
    visited = set()
    while tip in parents:
        if tip in visited:
            raise ValueError(f"Cycle in memory history at {tip}")
        visited.add(tip)
        lineage.append(tip)
        tip = parents[tip]
    if tip is not None:
        if tip not in paths:
            raise ValueError(f"Missing archived memory parent {tip}")
        yield from (_read_digest(paths[ident]) for ident in ordered[:ordered.index(tip) + 1])
    for ident in reversed(lineage):
        yield _read_digest(paths[ident])


def _journal(cursor: Path) -> Path:
    return cursor.with_name(f".{cursor.name}.intake.json")


def _draft(destination: Path, generation: UUID) -> Path:
    return destination.with_name(f".intake-{uuid5(generation, destination.name).hex}.tmp")


def recover_intake_batch(cursor: Path) -> None:
    journal = _journal(cursor)
    try:
        record = json.loads(journal.read_bytes())
    except FileNotFoundError:
        return
    generation = UUID(record["generation"])
    targets = [Path(path) for path in record["targets"]]
    if record["phase"] == "staging":
        # No public file can have changed before all drafts were closed.
        for path in targets:
            draft = _draft(path, generation)
            if draft.exists():
                draft.unlink()
    elif record["phase"] == "prepared":
        remaining = []
        for path, digest in zip(targets, record["digests"], strict=True):
            draft = _draft(path, generation)
            present = draft.exists()
            content = draft if present else path  # An earlier rename may have already delivered it.
            if hashlib.sha256(content.read_bytes()).hexdigest() != digest:
                raise RuntimeError(f"Intake batch content changed at {content}")
            if present:
                remaining.append((draft, path))
        for draft, path in remaining:
            replace_file(draft, path)
    else:
        raise ValueError(f"Unknown intake publication phase in {journal}")
    journal.unlink()


def publish_intake_batch(cursor: Path, files: list[tuple[Path, str]]) -> None:
    journal = _journal(cursor)
    generation = uuid4()
    # Resolve the parent, preserving replacement semantics for a symlink at the destination itself.
    targets = [path.parent.resolve() / path.name for path, _ in files]
    reserved = {cursor.parent.resolve() / name for name in (journal.name, cursor.name + ".guard")}
    locations = reserved.union(targets)
    if len(locations) != len(targets) + len(reserved) or any(locations.intersection(p.parents) for p in targets):
        raise ValueError("Intake outputs must have distinct file destinations")
    for path in targets:
        if path.is_dir() and not path.is_symlink():
            raise IsADirectoryError(str(path))
    record = {"generation": generation.hex, "targets": [str(path) for path in targets], "phase": "staging"}
    atomic_write_json(journal, record)
    digests = []
    for path, (_, text) in zip(targets, files):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.replace("\n", os.linesep).encode("utf-8")
        with _draft(path, generation).open("xb") as stream:
            stream.write(data)
        digests.append(hashlib.sha256(data).hexdigest())
    atomic_write_json(journal, {**record, "phase": "prepared", "digests": digests})
    for path in targets:
        replace_file(_draft(path, generation), path)
    journal.unlink()
