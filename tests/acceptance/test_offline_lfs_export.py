# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Run an offline fare reader from a tagged release that stores its table in Git LFS."""

import hashlib
import json
import os
import runpy
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import capability_portability


def observe(root):
    probes = Path(capability_portability.__file__).resolve().parents[2] / "tests/acceptance"
    helper = probes / "test_promotion_locked_dependencies.py"
    fixture = runpy.run_path(str(helper))["PromotionFixture"](
        root, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
    )
    git, write = fixture.git, fixture.write
    git("config", "lfs.storage", "fare cache")
    native = fixture.run("git", "lfs", "version").returncode == 0
    name = "capabilities/zone fares.bin"
    asset = write(name, "")
    attributes = write(".gitattributes", "*.bin filter=lfs -text\n")
    write("schemas/.gitattributes", "*.bin -filter\n")
    write("pyproject.toml", "")
    write("tests/station", "east")
    write("src/fare.py", """from pathlib import Path
import struct
table = (Path(__file__).resolve().parents[1] / 'capabilities/zone fares.bin').read_bytes()
print(struct.unpack_from('<I', table, 4)[0] if table.startswith(b'FARE') else 'unreadable')
""")

    def release(fare):
        data = b"FARE" + struct.pack("<I", fare) + bytes(range(256)) * 5000
        oid = hashlib.sha256(data).hexdigest()
        cached = fixture.repo / ".git/fare cache/objects" / oid[:2] / oid[2:4] / oid
        if native:
            asset.write_bytes(data)
            with asset.open("rb") as source:
                pointer = subprocess.check_output(["git", "lfs", "clean", name], stdin=source, cwd=fixture.repo,
                                                  env=fixture.env, timeout=20, stderr=subprocess.PIPE)
        else:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(data)
            pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n".encode()
        asset.write_bytes(pointer)
        write("schemas/example.bin", "").write_bytes(pointer)
        fixture.commit(f"publish fare {fare}")
        return pointer, data, cached

    pointer, data, cached = release(725)
    git("tag", "winter")
    _, newer, _ = release(1100)
    checkout = root / "operator"
    git("worktree", "add", "-q", "--detach", str(checkout), "HEAD")
    (checkout / attributes.name).write_text("*.bin -filter\n")
    git("-C", str(checkout), "add", ".gitattributes")
    (checkout / name).write_bytes(b"unpublished fare table")
    (fixture.repo / ".git/info/attributes").write_text("*.bin -filter\n")
    staged = git("-C", str(checkout), "diff", "--cached")

    def export(dest, ref, hydrate=True):
        command = [sys.executable, "-m", "blackhole_agent.capability_portability", "--repo", str(checkout),
                   "--revision", ref, "--export", str(dest)]
        result = fixture.run(*command, *(["--materialize-lfs"] if hydrate else []))
        if result.returncode == 2 and "unrecognized arguments: --materialize-lfs" in result.stderr:
            result = fixture.run(*command)  # Measure what the original export actually delivers.
        return result.returncode, json.loads(result.stdout)

    tagged, current, raw = (root / folder for folder in ("tagged", "current", "raw"))
    exports = [export(tagged, "winter"), export(current, "HEAD"), export(raw, "winter", False)]
    fares = [fixture.run(sys.executable, "-I", str(path / "src/fare.py")).stdout.strip()
             if (path / "src/fare.py").exists() else None for path in (tagged, current, raw)]
    exact = [(path / name).is_file() and (path / name).read_bytes() == expected
             for path, expected in ((tagged, data), (current, newer), (raw, pointer))]
    example = tagged / "schemas/example.bin"
    asset.write_bytes(pointer.rsplit(b"size ", 1)[0] + b"size 17\n")
    wrong_size = fixture.commit("mismatched pointer size")
    failures = {}
    for damage in ("wrong_size", "corrupt", "missing"):
        if damage == "corrupt":
            cached.write_bytes(bytes(len(data)))
        elif damage == "missing":
            cached.unlink()
        empty = root / damage
        empty.mkdir()
        code, report = export(empty, wrong_size if damage == "wrong_size" else "winter")
        failures[damage] = {"exit": code, "empty": not list(empty.iterdir()),
                            "identified_asset": name in report.get("error", "") and cached.name in report.get("error", "")}
    observed = dict(fares=fares, exports=[code for code, _ in exports], exact=exact, failures=failures,
                    pointer_source="git lfs clean" if native else "v1 fixture",
                    materialized_files=[report.get("lfs_files", 0) for _, report in exports],
                    staged_edit_preserved=bool(staged) and git("-C", str(checkout), "diff", "--cached") == staged,
                    raw_example=example.is_file() and example.read_bytes() == pointer,
                    operator_bytes=(checkout / name).read_bytes().decode())
    if any(code for code, _ in exports):
        observed["errors"] = [report.get("error") for code, report in exports if code]
    passed = (observed["exports"] == [0, 0, 0] and fares == ["725", "1100", "unreadable"] and all(exact)
              and observed["materialized_files"] == [1, 1, 0] and observed["staged_edit_preserved"]
              and observed["raw_example"] and observed["operator_bytes"] == "unpublished fare table"
              and all(row == {"exit": 1, "empty": True, "identified_asset": True} for row in failures.values()))
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="offline-fares-") as directory:
        print(json.dumps(observe(Path(directory))))
