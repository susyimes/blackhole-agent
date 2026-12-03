"""Replay the July 2 ownership transfer and a second project claiming the vacated name."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from typer.testing import CliRunner

from blackhole_agent import github_growth as growth


# Selected search fields from the July 2 digests at 08:07, 10:28 and 10:48 UTC.
# Both GitHub URLs resolve to 1284139792. Only the replacement is synthetic.
PROJECT = "Awesome-Blender-Seedance-Workflow-Usecases"
OLD, NEW = f"cheercheung/{PROJECT}", f"Evolink-AI/{PROJECT}"
ORIGINAL, REPLACEMENT = 1284139792, 9000000001
SCANS = (
    [(None, OLD, 262)], [(ORIGINAL, OLD, 273)],
    [(REPLACEMENT, OLD, 273)],
    [(REPLACEMENT, OLD, 274), (ORIGINAL, NEW, 273)],
    [(ORIGINAL, NEW, 273), (REPLACEMENT, OLD, 274)],
)


def poll(output, index):
    def serve(session, request, **kwargs):
        path = urlsplit(request.url).path
        if path == "/search/repositories":
            data = {"items": []}
            for ident, name, stars in SCANS[index]:
                row = {"full_name": name, "html_url": f"https://github.com/{name}", "stargazers_count": stars,
                       "forks_count": 20 if index == 0 else 21, "language": "Python", "created_at": "2026-06-29T15:03:09Z",
                       "pushed_at": "2026-07-01T17:09:29Z" if index == 0 else "2026-07-02T08:38:12Z",
                       "description": "Curated Blender + Seedance workflows for "
                       "AI filmmaking: previs, camera control, Blender MCP, reference video, and agent-guided use cases."}
                if ident is not None:
                    row["id"] = ident
                data["items"].append(row)
        elif path in {f"/repos/{name}/events" for _, name, _ in SCANS[index]}:
            data = []
        else:
            raise ValueError(f"Unexpected request {path}")
        response = requests.Response()
        response.status_code, response.request = 200, request
        response._content, response._content_consumed = json.dumps(data).encode(), True
        return response

    with patch.object(requests.Session, "send", serve):
        growth.run_intake_once(output_dir=output, repo_path=output, trend_config=growth.GitHubTrendConfig(),
                               proposal_mode="heuristic")


def observe(output):
    digests = []
    for index in range(len(SCANS)):
        subprocess.run([sys.executable, __file__, str(output), str(index)], check=True, timeout=20)
        digests.append(json.loads((output / "latest.json").read_bytes()))
    claimant = digests[2]["source"]["repositories"][0]
    transfer = next(row for row in digests[3]["source"]["repositories"] if row["full_name"] == NEW)
    rank = [proposal["evidence_urls"][0] for proposal in digests[3]["proposals"]]
    ids = [item["item_id"] for digest in digests for item in digest["items"]]
    memory = output / "memory.json"
    live = memory.read_bytes()
    counts = {name: stats["useful_signals"] for name, stats in json.loads(live)["repositories"].items()}
    memory.unlink()
    rebuild = CliRunner().invoke(growth.app, ["--rebuild-memory", "--output-dir", str(output)])
    observed = {"claimant_first_seen": claimant["first_seen"], "claimant_delta": claimant["star_delta_since_last_run"],
                "transfer_first_seen": transfer["first_seen"], "transfer_delta": transfer["star_delta_since_last_run"],
                "previous_name": transfer.get("previous_full_name"), "rank": rank, "useful_signals": counts,
                "items_per_poll": [len(d["items"]) for d in digests], "distinct_items": len(set(ids)),
                "identical_rebuild": rebuild.exit_code == 0 and memory.read_bytes() == live}
    passed = (claimant["first_seen"] is True and claimant["star_delta_since_last_run"] is None
              and transfer["first_seen"] is False and transfer["star_delta_since_last_run"] == 0
              and transfer.get("previous_full_name") == OLD and transfer["changed_fields"] == ["full_name"]
              and rank == [f"https://github.com/{NEW}", f"https://github.com/{OLD}"]
              and observed["items_per_poll"] == [1, 1, 1, 2, 0] and len(set(ids)) == 5
              and counts == {NEW: 3, OLD: 2} and observed["identical_rebuild"])
    return {"passed": passed, "observed": observed}


def test_repository_transfer(tmp_path):
    verdict = observe(tmp_path)
    assert verdict["passed"], verdict["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 3:
        poll(Path(sys.argv[1]), int(sys.argv[2]))
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
