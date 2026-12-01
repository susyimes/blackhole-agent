"""Diagnose a dependency-only promotion failure from an actual archived pytest check."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from importlib.metadata import distributions
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from blackhole_agent import suite_shards


class PromotionFixture:
    def __init__(self, root, *, checkout="repo", **env):
        self.repo, self.receipt = root / checkout, root / "pass.json"
        self.repo.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTEST_", "RUFF_"))}
        self.env.update(PYTHONPATH=str(Path(suite_shards.__file__).resolve().parents[1]), PYTHONUTF8="1",
                        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", **env)
        self.git("init", "-q")

    def run(self, *args, **env):
        return subprocess.run(args, cwd=self.repo, env={**self.env, **env}, capture_output=True,
                              encoding="utf-8", timeout=60)

    def git(self, *args):
        result = self.run("git", "-c", "user.name=Replay Fixture", "-c", "user.email=replay@example.invalid",
                          "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false", "-c", "core.hooksPath=.no-hooks", *args)
        result.check_returncode()
        return result.stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def write(self, relative, source):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def state(self):
        return [self.git(*command) for command in (("show-ref",), ("rev-parse", "HEAD"), ("diff", "--cached"),
                ("diff",), ("status", "--porcelain=v1", "--untracked-files=all"), ("worktree", "list", "--porcelain"))]

    def dirty(self, path):
        path.write_text("# staged operator edit\n", encoding="ascii")
        self.git("add", str(path))
        path.write_text("# unstaged operator edit\n", encoding="ascii")
        return self.state()

    def diagnose(self, *options, timeout=15, **env):
        result = self.run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion",
                          str(self.receipt), "--shard-timeout", str(timeout), *options, **env)
        return result.returncode, json.loads(result.stdout) if result.stdout else {}

    def replay(self, target, candidate, check, **env):
        record = {"target_before": target, "candidate_head": candidate, "health_checks": [check]}
        self.receipt.write_text(json.dumps({"pass_id": "promotion-fixture", "promotion_result": record}), encoding="utf-8")
        return self.diagnose(**env)

    def rejected(self, snapshot, check, *options, **kwargs):
        gate = dict(accepted=False, requested=True, validation_replay=[snapshot, check])
        self.receipt.write_text(json.dumps({"milestone_gate": gate}), encoding="utf-8")
        return self.diagnose(*options, **kwargs)


def write_wheel(path, project, version, files, *, compression=ZIP_STORED):
    info = f"{project.replace('-', '_')}-{version}.dist-info"
    files = {**files,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {project}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    with ZipFile(path, "w", compression) as archive:
        rows = []
        for name, value in files.items():
            data = value.encode() if isinstance(value, str) else value
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            rows.append(f"{name},sha256={digest},{len(data)}")
            archive.writestr(name, data)
        record = f"{info}/RECORD"
        archive.writestr(record, "\n".join([*rows, record + ",,", ""]))
    return path


def observe(root):
    fixture = PromotionFixture(
        root, UV_OFFLINE="1", UV_CACHE_DIR=str(root / "cache"), UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS="never",
        UV_PROJECT_ENVIRONMENT=str(root / "original"),
    )
    wheels = fixture.repo / "wheels"
    wheels.mkdir()
    installed_pytest = {"pytest", "pygments", "iniconfig", "packaging", "pluggy", "colorama", "exceptiongroup", "tomli"}
    # Copy the installed pure Python code into an offline fixture wheel.
    files = {path.as_posix(): path.locate().read_bytes() for dist in distributions()
             if dist.name.lower() in installed_pytest for path in dist.files or ()
             if not path.parts[0].endswith(".dist-info") and not path.is_absolute()
             and ".." not in path.parts and "__pycache__" not in path.parts}
    (fixture.repo / "test_order.py").write_text("from price_book import quote\n\ndef test_order():\n    assert quote(5) == 35\n")
    manifest = fixture.repo / "pyproject.toml"
    commits = []
    for version, rate in (("1", 7), ("2", 13)):
        wheel = write_wheel(wheels / f"invoice_tool-{version}-py3-none-any.whl", "invoice-tool", version,
                            {"price_book.py": f"def quote(units): return units * {rate}\n", **files},
                            compression=ZIP_DEFLATED)
        manifest.write_text('[project]\nname = "catalog"\nversion = "1"\nrequires-python = ">=3.10"\n'
                            '[project.optional-dependencies]\ndev = ["invoice-tool"]\n[tool.uv.sources]\n'
                            f'invoice-tool = {{path = "wheels/{wheel.name}"}}\n', encoding="utf-8")
        fixture.run("uv", "lock").check_returncode()
        commits.append(fixture.commit(f"pricing wheel {version}"))
    original = fixture.run("uv", "run", "--locked", "--extra", "dev", "python", "-m", "pytest", "-q", "-p", "no:cacheprovider")
    fixture.git("restore", "--source", commits[0], "--", "uv.lock")
    stale = fixture.commit("save stale lock")
    manifest.write_text("operator edit\n", encoding="utf-8")
    dirty = fixture.state()

    def replay(candidate):
        code, report = fixture.replay(
            commits[0], candidate, {"returncode": original.returncode, "stdout_tail": original.stdout},
            UV_PROJECT=str(root / "foreign project"), UV_WORKING_DIR=str(root / "foreign project"),
            UV_PROJECT_ENVIRONMENT=str(root / "foreign venv"),
        )
        case = next(iter(report["cases"]), {})
        return [code, case.get("outcome"), case.get("candidate", {}).get("message"),
                report.get("candidate", {}).get("error")]

    good, bad = replay(commits[1]), replay(stale)
    untouched = fixture.state() == dirty and not (root / "foreign venv").exists() and not (fixture.repo / ".venv").exists()
    passed = (original.returncode == 1 and good[:2] == [0, "introduced"] and "65" in (good[2] or "")
              and bad[:2] == [1, "inconclusive"] and "lock" in (bad[3] or "").lower() and untouched)
    return {"passed": passed, "observed": {"receipt_exit": original.returncode, "comparison": good,
                                         "stale_lock": bad, "checkout_preserved": untouched}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-promotion-lock-") as directory:
        print(json.dumps(observe(Path(directory).resolve())))
