# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Run a tariff calculator from a dirty checkout's current and tagged releases."""

import json
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import capability_portability as portability


def observe(scratch):
    helper = Path(portability.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = runpy.run_path(str(helper))["PromotionFixture"](scratch)
    write, git = fixture.write, fixture.git
    rules = "schemas/rates.json"
    write(".gitattributes", "*.json export-ignore\n*.txt export-subst\n*.bin -text\n")
    write("src/quote.py", """from pathlib import Path
import json
root = Path(__file__).resolve().parents[1]
rules = root / 'schemas/rates.json'
rate = json.loads(rules.read_bytes())['rate'] if rules.exists() else None
print(json.dumps([rate * 3 if rate is not None else None,
                  (root / 'capabilities/stamp.txt').read_bytes().decode().strip(),
                  (root / 'tests/meter.bin').read_bytes().hex()]))
""")
    write("capabilities/stamp.txt", "$Format:%H$\n")
    write("tests/meter.bin", "").write_bytes(b"\x00\xff\r\n")
    write("pyproject.toml", "")
    write("notes.md", "private to the working repository")
    write(rules, '{"rate":7}')
    release = fixture.commit("first tariff")
    git("tag", "-a", "tariff-v1", "-m", "published tariff")
    write(rules, '{"rate":11}')
    head = fixture.commit("second tariff")
    write(rules, '{"rate":17}')
    git("add", "--", rules)
    write(rules, '{"rate":23}')
    write("src/scratch.py", "local edit")
    before = fixture.state()

    def quote(dest):
        if not (dest / "src/quote.py").exists():
            return None
        run = fixture.run(sys.executable, "-I", str(dest / "src/quote.py"))
        return json.loads(run.stdout) if run.returncode == 0 else run.stderr.strip().splitlines()[-1]

    def export(dest, ref):
        return fixture.run(sys.executable, "-m", "blackhole_agent.capability_portability", "--repo", str(fixture.repo),
                           "--revision", ref, "--export", str(dest))

    current, tagged = scratch / "current", scratch / "tagged"
    with patch.object(portability, "REPO_ROOT", fixture.repo):
        current_info = portability.checkout_pristine_source(current)
    result = export(tagged, "tariff-v1")
    tag_info = json.loads(result.stdout) if result.returncode == 0 else {}
    expected_files = {"src/quote.py", rules, "tests/meter.bin", "capabilities/stamp.txt", "pyproject.toml"}

    def matches(dest, commit):
        names = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
        exact = []
        for name in sorted(names & expected_files):
            reference = subprocess.check_output(["git", "show", f"{commit}:{name}"], cwd=fixture.repo, env=fixture.env)
            if (dest / name).read_bytes() == reference:
                exact.append(name)
        return sorted(names), exact

    missing = scratch / "missing"
    refused = export(missing, "unknown-tariff").returncode != 0 and not missing.exists()
    occupied = export(current, "tariff-v1").returncode != 0
    current_files, current_exact = matches(current, head)
    tagged_files, tagged_exact = matches(tagged, release)
    observed = {"current_quote": quote(current), "tagged_quote": quote(tagged),
                "current_files": current_files, "tagged_files": tagged_files,
                "byte_exact_files": [len(current_exact), len(tagged_exact)],
                "current_commit": current_info.get("commit"), "tagged_commit": tag_info.get("commit"),
                "source_preserved": fixture.state() == before, "unknown_ref_refused": refused, "occupied_refused": occupied}
    passed = (observed["current_quote"] == [33, "$Format:%H$", "00ff0d0a"]
              and observed["tagged_quote"] == [21, "$Format:%H$", "00ff0d0a"]
              and current_files == current_exact == tagged_files == tagged_exact == sorted(expected_files)
              and current_info.get("commit") == head and tag_info.get("commit") == release
              and observed["source_preserved"] and refused and occupied)
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="portable-release-") as directory:
        print(json.dumps(observe(Path(directory))))
