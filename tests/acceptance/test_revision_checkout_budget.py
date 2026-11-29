"""Check mission admission, exact checkout bytes, and Git's native checkout workers."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import storage_budget as budget
from blackhole_agent.unbound import create_mission


def observe(root: Path, case: str) -> dict:
    repo, temp, destination = (root / name for name in ("repo", "temp", "missions"))
    for path in (repo, temp):
        path.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE).decode().strip()

    marker = root / "filter-ran"
    trace = root / "git-trace.jsonl"
    with patch.dict(os.environ, TEMP=str(temp), TMP=str(temp), BUDGET_FILTER_MARKER=str(marker), UV_OFFLINE="1",
                    GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="0"):
        os.environ.pop("GIT_CONFIG_PARAMETERS", None)
        git("init", "-qb", "main")
        git("config", "core.autocrlf", "true")
        git("config", "user.email", "budget@example.invalid")
        git("config", "user.name", "Budget probe")
        small = {".gitignore": b"/local-cache\n", ".gitattributes": b"* text eol=lf\nseed.bin -text\n",
                 "seed.bin": b"\x00\r\n" * (1 << 19), "seed": b"base\n" * (1 << 19)}
        for name, data in small.items():
            (repo / name).write_bytes(data)
        git("add", ".")
        git("commit", "-qm", "small checkout")
        main = git("rev-parse", "HEAD")
        git("switch", "-qc", "larger")
        lf = b"row\n" * 32768
        attrs = (b'* -text\nwin/* text eol=crlf\nunix/* text eol=lf\n" leading" text eol=lf ident\n'
                 b'wide text eol=lf working-tree-encoding=UTF-16LE\nliteral text=unset\n')
        if case == "external":
            attrs += b"binary eol=lf filter=fixture\n"
        large = {**small, ".gitattributes": attrs, "win/same blob": lf, "unix/same blob": lf,
                 " leading": b"$Id$", "binary": b"a\0b\r\n" * 256,
                 "wide": "wide\n".encode("utf-16le"), "literal": b"literal\n"}
        if case in {"parallel", "serial"}:
            large.update({f"assets/{i}.bin": b"\0packed\r\n" for i in range(192)})
        for name, data in large.items():
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_bytes(data)
        git("add", ".")
        git("commit", "-qm", "larger checkout")
        grown = git("rev-parse", "HEAD")
        ident = git("rev-parse", "HEAD: leading")
        git("switch", "-q", "main")
        if case == "external":
            git("config", "filter.fixture.smudge", 'echo ran > "$BUDGET_FILTER_MARKER" && cat')
        if case == "serial":
            git("config", "checkout.workers", "1")
        large["win/same blob"] = lf.replace(b"\n", b"\r\n")
        large[" leading"] = f"$Id: {ident} $".encode()
        large["literal"] = b"literal\r\n"
        expected = small if case == "small" else large
        target = main if case == "small" else grown
        git("branch", "requested", target)

        def run(command, **options):
            if case == "small" and command[-6:-3] == ["worktree", "add", "-b"]:
                git("update-ref", "refs/heads/requested", grown, main)
            return subprocess.run(command, **options)

        charge = sum(map(len, expected.values()))
        cache = b"operator data" * (32768 if case == "small" else 1)
        (repo / "local-cache").write_bytes(cache)
        used = sum(path.stat().st_size for path in repo.rglob("*") if path.is_file())
        cap = used + charge + (-16384 if case == "oversized" else 16384)
        reason = ""
        workspace = None
        with patch.dict(os.environ, GIT_TRACE2_EVENT=str(trace)), patch.multiple(
            budget, LOADED_CONTROLLER_SHA=main, CAP_BYTES=cap, PREVENTIVE_BYTES=cap,
        ), patch.object(os, "cpu_count", return_value=4), patch.object(Path, "home", return_value=temp):
            try:
                state = create_mission(repo_path=repo, target_branch="requested", worktree_parent=destination,
                                       goal="Measure this checkout", done_when="The requested files are ready",
                                       command_runner=run)
                workspace = Path(json.loads(state.read_bytes())["workspace_path"])
            except budget.StorageBudgetRefusal as exc:
                reason = exc.reason
        expansion = json.loads((repo / ".blackhole-agent/unbound/storage-budget.json").read_bytes())["expansion"]
        events = list(map(json.loads, trace.read_bytes().splitlines()))
        return {
            "reason": reason, "created": destination.exists(), "branch_created": bool(git("branch", "--list", "unbound/*")),
            "files_match": workspace is not None and all((workspace / k).read_bytes() == v for k, v in expected.items()),
            "clean": workspace is not None and not git("-C", str(workspace), "status", "--porcelain", "--untracked-files=all"),
            "requested_head": workspace is not None and git("-C", str(workspace), "rev-parse", "HEAD") == target,
            "controller_intact": git("rev-parse", "HEAD") == main and (repo / "local-cache").read_bytes() == cache,
            "quoted_target": expansion.get("checkout_commit") == target, "filter_ran": marker.exists(),
            "branch_advanced": git("rev-parse", "requested") != target,
            "charged_bytes": expansion["additional_bytes"], "expected_bytes": None if case == "external" else charge,
            "filtered_blob_streams": sum("--filters" in e.get("argv", []) for e in events if e["event"] == "start"),
            "checkout_workers": sum("checkout--worker" in e.get("argv", []) for e in events if e["event"] == "child_start"),
        }


def main():
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="revision-budget-") as folder:
            for case in ("small", "oversized", "fits", "external", "parallel", "serial"):
                observed[case] = observe(Path(folder) / case, case)
        refusals = {"oversized": "would_cross_cap", "external": "checkout_size_unknown"}
        passed = all(
            row["created"] == row["branch_created"] == row["files_match"] == row["clean"]
            == row["requested_head"] == (case not in refusals)
            and row["reason"] == refusals.get(case, "") and row["charged_bytes"] == row["expected_bytes"]
            and row["controller_intact"] and row["quoted_target"] and not row["filter_ran"]
            and row["branch_advanced"] == (case == "small")
            and (row["filtered_blob_streams"] == 0) == (case == "small")
            and row["checkout_workers"] == (4 if case == "parallel" else 0)
            for case, row in observed.items()
        )
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}))


if __name__ == "__main__":
    main()
