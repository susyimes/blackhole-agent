"""Restore a failed growth worker's staged and working files in an independent clone."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


RULES = {".gitattributes": b"* -text\n", ".gitignore": b".env\n"}
BASE = {**RULES, "model.txt": b"before\n", "table.bin": b"\x00\xff", "obsolete.txt": b"old\n"}
EDITS = {"model.txt": b"final working version\n", "table.bin": bytes(range(256)), "src/new [例].py": b"answer = 42\n"}
STAGED_ONLY = "draft [1].bin"
STAGED_BYTES = b"\0staged-only\xff" * 32


def git(repo, *args, check=True):
    return subprocess.run(["git", "-c", "core.hooksPath=", *args], cwd=repo, capture_output=True, check=check)


def editor(mode):
    if mode == "clean":
        return 19
    Path("model.txt").write_bytes(b"staged version\n")
    Path(STAGED_ONLY).write_bytes(STAGED_BYTES)
    Path("credentials.json").write_bytes(b"private fixture")
    git(".", "add", "model.txt", STAGED_ONLY, "credentials.json")
    Path(STAGED_ONLY).unlink()
    if mode == "index-only":
        Path("model.txt").write_bytes(BASE["model.txt"])
        Path("credentials.json").unlink()
        return 19
    for name, data in EDITS.items():
        Path(name).parent.mkdir(exist_ok=True)
        Path(name).write_bytes(data)
    git(".", "rm", "-q", "obsolete.txt")
    Path(".env").write_bytes(b"ignored local file")
    git(".", "init", "-q", "nested")
    if mode == "timeout":
        time.sleep(60)
    return 19


def observe(root):
    ambient = {"OPENAI_API_KEY", "OPENAI_BASE_URL", "GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in ambient}
    with patch.dict(os.environ, {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}, clear=True):
        try:
            return exercise(root)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            return {"passed": False, "observed": {"error": str(error)}}


def exercise(root):
    from blackhole_agent import github_growth as growth

    seed = root / "seed"
    git(root, "init", "-qb", "main", str(seed))
    for name, data in BASE.items():
        (seed / name).write_bytes(data)
    git(seed, "add", ".")
    git(seed, "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid", "-c", "commit.gpgSign=false",
        "commit", "-qm", "base")
    base = git(seed, "rev-parse", "HEAD").stdout.decode().strip()
    observed, passed = {}, True
    output = root / "growth"
    for provider, mode in (("codex", "timeout"), ("grok", "exit"), ("kimi", "exit"), ("kimi", "clean"),
                           ("codex", "dirty"), ("grok", "index-only")):
        name = f"{provider}-{mode}"
        prior_patches = set(output.glob("*.patch"))
        with TemporaryDirectory(dir=root) as directory:
            repo = Path(directory)
            git(root, "clone", "-q", str(seed), str(repo))
            if mode == "dirty":
                (repo / "operator.txt").write_text("pending before dispatch")
            plan = growth.build_self_evolution_plan({}, repo_path=repo, force=True)

            def transport(command, **kwargs):
                if command[0] == "git":
                    return subprocess.run(command, **kwargs)
                return subprocess.run([sys.executable, __file__, mode], cwd=repo, capture_output=True,
                                      text=True, timeout=kwargs["timeout"])

            runner = getattr(growth, f"run_self_evolution_{provider}")
            error = ""
            with patch("shutil.which", return_value=sys.executable), growth.console.capture():
                try:
                    runner(plan, output_dir=output, model="fixture", command_runner=transport,
                           allow_dirty=mode == "dirty", timeout_seconds=6 if mode == "timeout" else 20)
                except (RuntimeError, TimeoutError) as exc:
                    error = str(exc)
            receipt = json.loads((output / f"latest-{provider}-run.json").read_bytes())
            passed &= any(json.loads(p.read_bytes()) == receipt for p in output.glob(f"{provider}-run-*.json"))
            staged = git(repo, "show", ":model.txt").stdout.decode().strip()
            index = git(repo, "ls-files", "--stage", "-z", "--", ".", ":(exclude)credentials.json").stdout
            pinned = git(repo, "rev-parse", "HEAD").stdout.decode().strip() == base

        recovery = receipt.get("edit_recovery") or {}
        patch_name = recovery.get("patch")
        staged_patch = recovery.get("staged_patch")
        details = {"exit": receipt["returncode"], "original_removed": not repo.exists(), "staged_before_removal": staged}
        if mode in {"clean", "dirty"}:
            details["exported_patches"] = len(set(output.glob("*.patch")) - prior_patches)
            passed &= details["exported_patches"] == 0 and not (staged_patch or patch_name)
        else:
            review = root / f"review-{name}"
            git(root, "clone", "-q", str(seed), str(review))
            if patch_name:
                git(review, "apply", "--check", "--index", str(output / patch_name))
                git(review, "apply", str(output / patch_name))
            if staged_patch:
                git(review, "apply", "--cached", str(output / staged_patch))
            files = {p.relative_to(review).as_posix(): p.read_bytes() for p in review.rglob("*")
                     if not p.is_relative_to(review / ".git") and p.is_file()}
            restored = files == (BASE if mode == "index-only" else RULES | EDITS)
            staged_restored = (git(review, "ls-files", "--stage", "-z").stdout == index
                               and git(review, "show", ":" + STAGED_ONLY, check=False).stdout == STAGED_BYTES)
            details.update(working_restored=restored, staged_restored=staged_restored)
            passed &= restored and staged_restored and recovery.get("base_head") == base
        passed &= (("timed out" if mode == "timeout" else "exit code 19") in error
                   and receipt["returncode"] == (124 if mode == "timeout" else 19)
                   and receipt["timed_out"] == (mode == "timeout")
                   and pinned and not repo.exists() and staged == ("before" if mode == "clean" else "staged version"))
        observed[name] = details
    return {"passed": passed and git(seed, "status", "--porcelain").stdout == b"", "observed": observed}


def test_failed_growth_patch(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result


if __name__ == "__main__":
    if len(sys.argv) == 2:
        raise SystemExit(editor(sys.argv[1]))
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
