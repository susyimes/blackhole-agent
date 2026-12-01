"""Recover the edits lost with the candidate in supervisor wake 20260706T072237Z."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


RESTORED = {"model.txt": b"final working version\n", "table.bin": bytes(range(256)), "src/new [例].py": b"answer = 42\n"}


def git(repo, *args, check=True):
    return subprocess.run(["git", "-c", "core.hooksPath=", *args], cwd=repo, capture_output=True, check=check)


def editor(mode):
    if mode != "clean":
        Path("model.txt").write_bytes(b"staged version\n")
        git(".", "add", "model.txt")
        for name, data in RESTORED.items():
            Path(name).parent.mkdir(exist_ok=True)
            Path(name).write_bytes(data)
        Path("obsolete.txt").unlink()
        Path(".env").write_bytes(b"ignored local file")
        Path("credentials.json").write_bytes(b"private fixture")
        git(".", "init", "-q", "nested")
    if mode == "timeout":
        time.sleep(60)
    return 19


def observe(root):
    ambient = {"OPENAI_API_KEY", "OPENAI_BASE_URL", "GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k not in ambient}
    with patch.dict(os.environ, {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}, clear=True):
        return exercise(root)


def exercise(root):
    from blackhole_agent import github_growth as growth

    seed = root / "seed"
    git(root, "init", "-qb", "main", str(seed))
    for name, data in {".gitattributes": b"* -text\n", ".gitignore": b".env\n", "model.txt": b"before\n",
                       "table.bin": b"\x00\xff", "obsolete.txt": b"old\n"}.items():
        (seed / name).write_bytes(data)
    git(seed, "add", ".")
    git(seed, "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid", "-c", "commit.gpgSign=false",
        "commit", "-qm", "base")
    base = git(seed, "rev-parse", "HEAD").stdout.decode().strip()
    observed, passed = {}, True
    output = root / "growth"
    for provider, mode in (("codex", "timeout"), ("grok", "exit"), ("kimi", "exit"), ("kimi", "clean"),
                           ("codex", "dirty")):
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
                           allow_dirty=mode == "dirty", timeout_seconds=3 if mode == "timeout" else 15)
                except (RuntimeError, TimeoutError) as exc:
                    error = str(exc)
            receipt = json.loads((output / f"latest-{provider}-run.json").read_bytes())
            passed &= any(json.loads(p.read_bytes()) == receipt for p in output.glob(f"{provider}-run-*.json"))
            staged = git(repo, "show", ":model.txt").stdout.decode().strip()
            pinned = git(repo, "rev-parse", "HEAD").stdout.decode().strip() == base

        recovery = receipt.get("edit_recovery") or {}
        patch_name = recovery.get("patch")
        restored = False
        if patch_name:
            review = root / f"review-{name}"
            git(root, "clone", "-q", str(seed), str(review))
            applied = git(review, "apply", "--index", str(output / patch_name), check=False).returncode
            restored = (applied == 0 and all((review / f).is_file() and (review / f).read_bytes() == data
                                             for f, data in RESTORED.items())
                        and not (review / "obsolete.txt").exists() and not (review / ".env").exists()
                        and len(git(review, "diff", "--cached", "--name-only", "-z").stdout.split(b"\0")[:-1]) == 4)
        code = receipt["returncode"]
        expected_code = 124 if mode == "timeout" else 19
        passed &= (("timed out" if mode == "timeout" else "exit code 19") in error and code == expected_code
                   and receipt["timed_out"] == (mode == "timeout")
                   and pinned and not repo.exists() and staged == ("before" if mode == "clean" else "staged version"))
        passed &= (not patch_name and set(output.glob("*.patch")) == prior_patches if mode in {"clean", "dirty"}
                   else restored and recovery.get("base_head") == base)
        observed[name] = {"exit": code, "original_removed": not repo.exists(), "staged_before_removal": staged,
                          "patch": bool(patch_name), "restored": restored}
    return {"passed": passed and git(seed, "status", "--porcelain").stdout == b"", "observed": observed}


def test_failed_growth_patch(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result


if __name__ == "__main__":
    if len(sys.argv) == 2:
        raise SystemExit(editor(sys.argv[1]))
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
