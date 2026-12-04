"""Replay controller adoption against clean, dirty and diverged Git checkouts."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, encoding="utf-8").strip()


def prepare_checkout(repo: Path, case: str = "clean") -> str:
    """Create a stale controller and return the proposed commit."""
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "controller@test.local")
    git(repo, "config", "user.name", "Controller Test")
    git(repo, "config", "core.autocrlf", "false")
    marker = repo / "src/published_marker.py"
    marker.parent.mkdir()
    readme = repo / "README.md"
    readme.write_text("seed\n", encoding="utf-8")
    marker.write_text('VALUE = "stale"\n', encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "stale controller")

    def marker_branch(name):
        git(repo, "checkout", "-b", name)
        marker.write_text(f'VALUE = "{name}"\n', encoding="utf-8")
        git(repo, "commit", "-am", name)
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "main")
        return head

    target = marker_branch("published")
    git(repo, "update-ref", "refs/remotes/origin/main", target)
    if case == "dirty":
        readme.write_text("dirty local\n", encoding="utf-8")
    elif case == "diverged":
        target = marker_branch("side")
        readme.write_text("local edit\n", encoding="utf-8")
        git(repo, "commit", "-am", "local main")
    return target


def read_marker(repo):
    script = "import sys; sys.path.insert(0, 'src'); from published_marker import VALUE; print(VALUE)"
    run = subprocess.run([sys.executable, "-I", "-B", "-c", script], cwd=repo, capture_output=True, text=True)
    return run.stdout.strip() if run.returncode == 0 else ""


def observe(repo, case, adopt):
    target = prepare_checkout(repo, case)
    before = git(repo, "rev-parse", "HEAD")
    readme = repo / "README.md"
    original = readme.read_text(encoding="utf-8")
    report = adopt(repo, target)
    reset = report.get("reset_used") is True
    for command in report.get("commands") or []:
        if {"reset", "--hard"}.intersection(command.split() if isinstance(command, str) else command):
            reset = True
    row = dict(head_before=before, head_after=git(repo, "rev-parse", "HEAD"), adopted=report.get("adopted"),
               reason=report.get("reason"), reset_used=reset)
    if case == "clean":
        row.update(moved=report.get("moved"), published=target, marker=read_marker(repo))
        passed = (row["adopted"] is True and row["moved"] is True and row["head_after"] == target != before
                  and row["marker"] == "published")
    else:
        row.update(readme=readme.read_text(encoding="utf-8"), readme_before=original)
        reason = "dirty" if case == "dirty" else "not_fast_forward"
        passed = (row["adopted"] is False and row["reason"] == reason and row["head_after"] == before
                  and row["readme"] == original == ("dirty local\n" if case == "dirty" else "local edit\n"))
    return passed and not reset, row


def main():
    with tempfile.TemporaryDirectory(prefix="controller-adopt-") as temporary:
        parent = Path(temporary)
        try:
            from blackhole_agent.controller_adoption import adopt_published_controller
        except ImportError as exc:
            repo = parent / "baseline"
            published = prepare_checkout(repo)
            observed = dict(imported=False, import_error=type(exc).__name__, adopted=False, published=published,
                            head=git(repo, "rev-parse", "HEAD"), marker=read_marker(repo))
            passed = False
        else:
            outcomes = {case: observe(parent / case, case, adopt_published_controller)
                        for case in ("clean", "dirty", "diverged")}
            passed = all(ok for ok, _ in outcomes.values())
            observed = dict(imported=True, **{case: row for case, (_, row) in outcomes.items()})
    print(json.dumps({"passed": passed, "observed": observed}, sort_keys=True))


if __name__ == "__main__":
    main()
