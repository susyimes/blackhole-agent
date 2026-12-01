# replay-input: .gitattributes
# replay-input: .gitignore
"""Invoke an absorbed palette reader from two fresh clones of its reviewed milestone."""

import importlib.util
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent import capability_absorption as absorption
from blackhole_agent.milestone_commit import preview_milestone_tree
from blackhole_agent.unbound import TurnDecision, commit_milestone


PALETTE = bytes.fromhex("00 0d 0a ff 80 20 0d 0a fe")
DEPENDENCY = b"""from pathlib import Path
from color_math._decimal import Decimal

def swatch(index):
    start = 3 * int(Decimal(index))
    return '#' + Path('palette.rgb').read_bytes()[start:start + 3].hex()
""".replace(b"\n", b"\r\n")
MODULE = Path(".forage-deps/swatches.py")
EXPECTED = "#0d0afe"


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, timeout=20).decode().strip()


def color(repo, capability_id):
    try:
        step = absorption.load_persisted_absorbed_steps(repo_root=repo)[capability_id]
        return step.invoke({"index": 2})["color"]
    except (KeyError, RuntimeError) as error:
        return str(error).splitlines()[-1]


def observe(base):
    source, repo = base / "source", base / "publisher"
    library_dir = source / MODULE.parent / "color_math"
    library_dir.mkdir(parents=True)
    spec = importlib.util.find_spec("_decimal")
    if spec and spec.origin and Path(spec.origin).is_file():
        library = Path(shutil.copy(spec.origin, library_dir))
    else:
        library = library_dir / "_decimal.py"
        library.write_bytes(b"from decimal import Decimal\n")
    (source / MODULE).write_bytes(DEPENDENCY)
    (source / "palette.rgb").write_bytes(PALETTE)
    (source / "tool.py").write_bytes(
        b"import json, sys\nsys.path.insert(0, '.forage-deps')\nfrom swatches import swatch\n"
        b"print(json.dumps({'color': swatch(json.load(sys.stdin)['index'])}))\n"
    )
    manifest = {
        "schema_version": 1, "slug": "palette-reader", "name": "Palette reader", "command": ["python", "tool.py"],
        "requires": ["index"], "provides": ["color"], "cases": [
            {"input": {"index": 0}, "expect": {"color": "#000d0a"}},
            {"input": {"index": 1}, "expect": {"color": "#ff8020"}},
        ],
    }
    (source / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
    receipt = absorption.absorb_external_capability(source, repo_root=repo)
    if not receipt["ok"]:
        return False, {"absorption": receipt}
    local = color(repo, receipt["capability_id"])
    git(repo, "init", "-q")
    for key, value in (("user.name", "Publisher"), ("user.email", "publisher@example.invalid"),
                       ("commit.gpgSign", "false"), ("core.hooksPath", ".no-hooks"), ("core.autocrlf", "true")):
        git(repo, "config", key, value)
    for name in (".gitattributes", ".gitignore"):
        shutil.copyfile(absorption.REPO_ROOT / name, repo / name)
    git(repo, "add", ".gitattributes", ".gitignore")
    git(repo, "commit", "-qm", "Seed checkout policy")
    scratch = Path("staging/extracted") / MODULE
    (repo / scratch.parent).mkdir(parents=True)
    (repo / scratch).write_bytes(b"forage scratch")
    reviewed = preview_milestone_tree(repo, subprocess.run)
    decision = TurnDecision.from_payload({"status": "milestone", "commit_message": "Ship palette reader"})
    commit = commit_milestone(repo, decision, 1, expected=reviewed)
    matches = git(repo, "rev-parse", f"{commit}^{{tree}}") == reviewed[1]
    scratch_kept = (repo / scratch).read_bytes() == b"forage scratch"
    observed = {"publisher_color": local, "decimal_module": library.name,
                "reviewed_tree_committed": matches, "scratch_kept": scratch_kept}
    passed = local == EXPECTED and matches and scratch_kept
    for autocrlf in ("false", "true"):
        clone = base / autocrlf
        git(base, "clone", "-q", "--no-local", "-c", f"core.autocrlf={autocrlf}", str(repo), str(clone))
        installed = clone / "capabilities/absorbed/palette-reader"
        output = color(clone, receipt["capability_id"])
        module, palette = installed / MODULE, installed / "palette.rgb"
        decimal_module = installed / library.relative_to(source)
        checks = {
            "module_bytes_exact": module.is_file() and module.read_bytes() == DEPENDENCY,
            "palette_bytes_exact": palette.is_file() and palette.read_bytes() == PALETTE,
            "decimal_bytes_exact": decimal_module.is_file() and decimal_module.read_bytes() == library.read_bytes(),
            "original_seal": absorption.tree_digest(installed) == receipt["vendored_tree_digest"],
            "scratch_absent": not (clone / scratch).exists(),
            "clean": not git(clone, "status", "--porcelain", "--untracked-files=all"),
        }
        observed[autocrlf] = {"color": output, **checks}
        passed = passed and output == EXPECTED and all(checks.values())
    return passed, observed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-palette-") as folder:
        passed, observed = observe(Path(folder))
    print(json.dumps({"passed": passed, "observed": observed}))
