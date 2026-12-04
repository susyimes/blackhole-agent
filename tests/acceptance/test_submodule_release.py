# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Run a shipping quote from two releases whose engine and rate table are separate Git repos."""

import hashlib
import json
import os
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import capability_portability


def observe(root):
    helpers = Path(capability_portability.__file__).resolve().parents[2] / "tests/acceptance"
    fixture = runpy.run_path(str(helpers / "test_promotion_locked_dependencies.py"))["PromotionFixture"]
    rates, engine, app = (fixture(root, checkout=name, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
                          for name in ("tables", "engine", "shipping"))
    table, library = "data/zone rates", "src/quote engine"
    asset = b"\x00\xffshipping label\r\n"
    oid = hashlib.sha256(asset).hexdigest()
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(asset)}\n".encode()
    rates.write(".gitattributes", "*.bin filter=lfs -text\n")
    rates.write("label.bin", "").write_bytes(pointer)
    leaf_pins = []
    for amount in (7, 11):
        rates.write("zone.json", json.dumps({"rate": amount}))
        leaf_pins.append(rates.commit(f"rate {amount}"))

    def add_module(parent, child, name, path):
        parent.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", "--name", name, str(child.repo), path)

    add_module(engine, rates, "prices.v1", table)
    engine.write("quote.py", """import json
from pathlib import Path
def quote(units):
    table = Path(__file__).parent / 'data/zone rates/zone.json'
    return units * json.loads(table.read_bytes())['rate']
""")
    engine_pins = []
    for pin in leaf_pins:
        engine.git("-C", table, "checkout", "-q", "--detach", pin)
        engine_pins.append(engine.commit("pin table"))
    absent = engine_pins[0]  # A real commit in the engine, absent from the table repository.
    engine.git("update-index", "--cacheinfo", "160000", absent, table)
    engine.git("commit", "-qm", "unavailable rate table")
    broken = engine.git("rev-parse", "HEAD")
    add_module(app, engine, "shipping/engine", library)
    app.write("src/ship.py", """import runpy
from pathlib import Path
print(runpy.run_path(str(Path(__file__).with_name('quote engine') / 'quote.py'))['quote'](3))
""")
    for name in ("tests/input", "schemas/input", "capabilities/input", "pyproject.toml"):
        app.write(name, "")

    reference = []
    for tag, pin in zip(("winter", "summer"), engine_pins):
        app.git("-C", library, "checkout", "-q", "--detach", pin)
        app.git("-c", "protocol.file.allow=always", "-C", library, "submodule", "update", "-q", "--init")
        app.commit(tag)
        app.git("tag", tag)
        result = app.run(sys.executable, "-I", "src/ship.py")
        result.check_returncode()
        reference.append(result.stdout.strip())
    cache = Path(app.git("-C", f"{library}/{table}", "rev-parse", "--path-format=absolute", "--git-common-dir"))
    obj = cache / "lfs/objects" / oid[:2] / oid[2:4] / oid
    obj.parent.mkdir(parents=True)
    obj.write_bytes(asset)
    app.git("-C", library, "checkout", "-q", "--detach", broken)
    app.commit("unavailable shipping release")
    app.git("submodule", "deinit", "-q", "--force", "--all")
    view = root / "operator"
    app.git("worktree", "add", "-q", "--detach", str(view), "HEAD")
    # Populate only the engine here. The nested table remains in the primary worktree's store.
    app.git("-c", "protocol.file.allow=always", "-C", str(view), "submodule", "update", "--init", "-q", "--", library)
    app.git("-C", str(view), "submodule", "deinit", "-q", "--force", "--all")
    metadata = view / ".gitmodules"
    metadata.write_text('[submodule "unpublished"]\npath = src/quote engine\n', encoding="utf-8")
    app.git("-C", str(view), "add", ".gitmodules")
    metadata.write_text("# operator edit\n", encoding="utf-8")

    def source_state():
        return [app.git("-C", str(view), *args) for args in (("rev-parse", "HEAD"), ("diff", "--cached"), ("diff",))]

    def export(tag, dest, *options):
        cmd = [sys.executable, "-m", "blackhole_agent.capability_portability", "--repo", str(view),
               "--export", str(dest), "--revision", tag]
        result = app.run(*cmd, *options, GIT_ALLOW_PROTOCOL="")
        if result.returncode == 2 and "unrecognized arguments: --recurse-submodules" in result.stderr:
            result = app.run(*cmd, *(arg for arg in options if arg != "--recurse-submodules"), GIT_ALLOW_PROTOCOL="")
        return result.returncode, json.loads(result.stdout)

    before = source_state()
    actual = []
    assets = []
    nested = f"{library}/{table}"
    for tag, options, expected in (("winter", (), pointer), ("summer", ("--materialize-lfs",), asset)):
        dest = root / tag
        code, report = export(tag, dest, "--recurse-submodules", *options)
        result = app.run(sys.executable, "-I", str(dest / "src/ship.py"))
        actual.append(result.stdout.strip() if code == result.returncode == 0 else
                      report.get("error") or result.stderr.splitlines()[-1])
        label = dest / nested / "label.bin"
        assets.append(label.is_file() and label.read_bytes() == expected)
    raw = root / "raw"
    raw_code, _ = export("winter", raw)
    empty = root / "incomplete"
    empty.mkdir()
    failure, info = export("HEAD", empty, "--recurse-submodules")
    reason = info.get("error", "")
    observed = {"git_checkout": reference, "offline_export": actual, "nested_assets_match": assets, "missing_exit": failure,
                "identified_mount_and_commit": nested in reason and absent in reason,
                "destination_empty": not any(empty.iterdir()), "source_preserved": before == source_state(),
                "module_worktrees_absent": not any((location / library / ".git").exists() for location in (view, app.repo)),
                "default_gitlink_empty": raw_code == 0 and not list((raw / library).iterdir())}
    passed = (actual == reference == ["21", "33"] and all(assets) and failure == 1 and all(
        observed[key] for key in ("identified_mount_and_commit", "destination_empty", "source_preserved",
                                  "module_worktrees_absent", "default_gitlink_empty")))
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="release-modules-") as scratch:
            result = observe(Path(scratch))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result = {"passed": False, "observed": {"fixture_error": str(error), "stderr": str(getattr(error, "stderr", ""))}}
    print(json.dumps(result))
