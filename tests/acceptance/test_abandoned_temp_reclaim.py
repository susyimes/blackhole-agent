"""Reclaim old blackhole scratch while retaining live, unrelated, and reparse targets."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path


def observe(root):
    from blackhole_agent.storage_budget import reclaim_abandoned_attributable_temps

    temp, target = root / "temp", root / "junction-target"
    abandoned, fresh, active, other = (
        temp / name for name in ("blackhole-acquire-old", "bh-unbound-fresh", "blackhole-btc-formal-active",
                                 "unrelated-scratch")
    )
    now = time.time()
    old = now - 172800
    files = {abandoned: "wheel.bin", fresh: "keep.bin", active: "live.bin", other: "stay.bin", target: "payload.bin"}
    for directory, name in files.items():
        directory.mkdir(parents=True)
        (directory / name).write_bytes(b"fixture")
        if directory != fresh:
            for path in (directory, directory / name):
                os.utime(path, (old, old))

    link = temp / "blackhole-link-old"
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
        kept = [directory.name for directory, name in files.items() if (directory / name).is_file()]
        skip = next((row["reason"] for row in report["skipped"] if Path(row["path"]) == link), "")
        link_intact = linked and link.is_dir() and "reparse" in skip
        passed = set(kept) == {path.name for path in (fresh, active, other, target)} and (not linked or link_intact)
        return {"passed": passed, "observed": {"kept": kept, "removed": report["removed"],
                                               "link_created": linked, "link_intact": link_intact, "link_reason": skip}}
    finally:
        if linked and os.name == "nt":
            os.rmdir(link)


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="ba-temp-reclaim-", ignore_cleanup_errors=True) as folder:
            outcome = observe(Path(folder))
    except Exception as error:
        outcome = {"passed": False, "observed": {"error": str(error)}}
    print(json.dumps(outcome))
