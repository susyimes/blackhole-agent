"""Reclaim abandoned bh- and ba- scratch from the same scope used for admission."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path


def observe(root):
    from blackhole_agent.storage_budget import reclaim_abandoned_attributable_temps

    temp, target = root / "temp", root / "junction-target"
    plugin, grok, fresh, active, other = (
        temp / name for name in ("bh-mcp-plugin-old", "ba-grok-old", "bh-fp-fresh",
                                 "ba-grok-active", "notes-oversize")
    )
    files = {plugin: "plugin.bin", grok: "probe.bin", fresh: "keep.bin", active: "live.bin", other: "stay.bin",
             target: "payload.bin"}
    now = time.time()
    old = now - 172800
    for directory, name in files.items():
        directory.mkdir(parents=True)
        (directory / name).write_bytes(b"fixture")
        if directory != fresh:
            for path in (directory, directory / name):
                os.utime(path, (old, old))

    link = temp / "bh-acq-link-old"
    if os.name == "nt":
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        linked = result.returncode == 0 and link.is_dir()
    else:
        link.symlink_to(target, target_is_directory=True)
        linked = True
    if linked:
        os.utime(link, (old, old))
    try:
        report = reclaim_abandoned_attributable_temps(temp, now=now, active_paths=[active])
        removed = sorted(Path(row["path"]).name for row in report["removed"])
        kept = [directory.name for directory, name in files.items() if (directory / name).is_file()]
        skip = next((row["reason"] for row in report["skipped"] if Path(row["path"]) == link), "")
        link_intact = linked and link.is_dir() and "reparse" in skip
        passed = (removed == sorted(path.name for path in (plugin, grok))
                  and set(kept) == {path.name for path in (fresh, active, other, target)} and (not linked or link_intact))
        return {"passed": passed, "observed": {"removed": removed, "kept": kept, "link_created": linked,
                                               "link_intact": link_intact, "link_reason": skip}}
    finally:
        if linked and os.name == "nt":
            os.rmdir(link)


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="counted-scratch-probe-", ignore_cleanup_errors=True) as folder:
            outcome = observe(Path(folder))
    except Exception as error:
        outcome = {"passed": False, "observed": {"error": str(error)}}
    print(json.dumps(outcome))
