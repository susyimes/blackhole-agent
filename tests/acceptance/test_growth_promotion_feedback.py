"""Rank new, equally relevant GitHub signals after local promotions and health rejections."""

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from blackhole_agent import github_growth as growth
from blackhole_agent.supervisor import SupervisorConfig, promote_candidate


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()


def archive_candidate(config, name, sources, *, broken=False, dirty_target=False):
    target, output = config.repo_path, config.resolved_growth_output_dir
    work = target.parent / name
    git(target, "worktree", "add", "-qb", name, str(work))
    point = growth.create_rollback_point(repo_path=work, status_porcelain="")
    growth.write_rollback_point(output, point)
    (work / "expected").write_text(name)
    (work / "actual").write_text("mismatch" if broken else name)
    git(work, "add", "actual", "expected")
    git(work, "commit", "-qm", name)
    head = git(work, "rev-parse", "HEAD")
    marker = target / "local-edit"
    if dirty_target:
        marker.touch()
    result = promote_candidate(config, candidate_repo_path=work, pass_id=name, candidate_branch=name, candidate_head=head)
    marker.unlink(missing_ok=True)
    record = {"pass_id": name, "cwd": str(work), "finish_head": head, "finish_branch": name,
              "promotion_result": asdict(result)}
    plan = {"branch_name": name, "repo_path": str(work), "source_digest_id": f"digest-{name}",
            "proposals": [{"evidence_urls": [f"https://github.com/{source}/issues/1"]} for source in sources]}
    (config.resolved_output_dir / f"supervisor-pass-{name}.json").write_text(json.dumps(record))
    (output / f"self-evolution-plan-{name}.json").write_text(json.dumps(plan))
    git(target, "worktree", "remove", str(work))
    return [result.promoted, [row.returncode for row in result.health_checks + result.post_merge_health_checks]]


REPOS = ["demo/rejected", "demo/unrated", "demo/promoted", "demo/patch", "demo/privacy"]


def poll(config, sequence):
    stamp = datetime.now(timezone.utc).isoformat()

    class Feed:
        def list_repository_events(self, repo, per_page):
            kind, key = ("PullRequestEvent", "pull_request") if repo == "demo/patch" else ("IssuesEvent", "issue")
            title = "avoid printing a private key" if repo == "demo/privacy" else "improve workflow"
            return [{"id": f"{sequence}-{repo}", "type": kind, "created_at": stamp, "payload": {key: {"title": title}}}]

    result = growth.run_intake_once(repos=REPOS, output_dir=config.resolved_growth_output_dir,
                                    repo_path=config.repo_path, proposal_mode="heuristic", client=Feed())
    digest = json.loads(result.json_path.read_bytes())
    package = growth.build_proposal_evidence_package(digest, max_items=3)
    return ([row["evidence_urls"][0].removeprefix("https://github.com/") for row in digest["proposals"]],
            [item["source_url"].removeprefix("https://github.com/") for item in package["items"]])


def observe(root):
    target = root / "target"
    git(root, "init", "-qb", "main", str(target))
    git(target, "config", "user.email", "probe@example.invalid")
    git(target, "config", "user.name", "Local probe")
    git(target, "config", "commit.gpgSign", "false")
    git(target, "config", "core.hooksPath", str(root / "no-hooks"))
    git(target, "commit", "--allow-empty", "-qm", "seed")
    config = SupervisorConfig(repo_path=target, output_dir=root / "supervisor", push_promotions=False,
                              health_commands=("git diff --quiet --no-index expected actual",))
    control, initial_context = poll(config, 0)
    health = {
        "promoted": archive_candidate(config, "good", ["DEMO/Promoted", "demo/promoted"]),
        "rejected": archive_candidate(config, "bad", ["demo/rejected"], broken=True),
        "mixed": archive_candidate(config, "mixed", ["demo/unrated", "demo/rejected"]),
        "dirty_target": archive_candidate(config, "dirty", ["demo/unrated"], dirty_target=True),
    }
    orders, contexts = zip(*(poll(config, i) for i in (1, 2)))
    memory = json.loads((config.resolved_growth_output_dir / "memory.json").read_bytes())
    outcomes = memory.get("promotion_outcomes", {})
    expected = ["demo/privacy", "demo/patch", "demo/promoted", "demo/unrated", "demo/rejected"]
    passed = (control == expected[:2] + REPOS[:3] and initial_context == control[:3]
              and all(order == expected for order in orders) and all(context == expected[:3] for context in contexts)
              and health == {"promoted": [True, [0, 0]], "rejected": [False, [1]],
                             "mixed": [True, [0, 0]], "dirty_target": [False, []]}
              and outcomes == {"demo/promoted": {"validated": 1, "failed": 0},
                               "demo/rejected": {"validated": 0, "failed": 1}})
    return {"passed": passed, "observed": {"before": control, "health": health, "next_polls": orders,
                                           "model_evidence": contexts, "source_outcomes": outcomes}}


def test_promotion_feedback(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory).resolve())))
