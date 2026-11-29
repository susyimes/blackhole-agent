"""Run a saved mission through a sign-in outage with offline CLI transcripts and a real Git worktree."""

import json
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import unbound


MODEL = "grok-4.7-xhigh"
GOAL = "Total the invoice amounts left in the worktree."
SIGN_IN = "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY environment variable."
START = datetime(2026, 11, 29, tzinfo=timezone.utc)


def seed(root):
    work = root / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
    (work / ".git/info/exclude").write_text(".blackhole-agent/\n", encoding="utf-8")
    budget = work / ".blackhole-agent/unbound/storage-budget.json"
    budget.parent.mkdir(parents=True)
    budget.write_text('{"worktree_reclaim":{"reclaimed":[]}}', encoding="utf-8")
    subprocess.run([
        "git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgSign=false", "commit", "-q", "--allow-empty", "-m", "start",
    ], cwd=work, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()
    # Start with the state an existing mission saved before the outage.
    state = dict(schema_version=1, mission_id="invoices", created_at="", updated_at="", repo_path=str(work),
                 workspace_path=str(work), branch="main", target_branch="main", goal=GOAL, done_when="Return the sum.",
                 stage="execution", selection_checked=True, kernel="cursor", model=MODEL, base_head=head,
                 last_milestone_head=head, session_started=True, session_id="original")
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")


def tick(root, minute):
    calls = []

    def wire(argv, *, cwd, **kwargs):
        def option(name):
            return argv[argv.index(name) + 1] if name in argv else ""

        cursor = "--workspace" in argv
        provider = "cursor" if cursor else "kimi"
        task = kwargs["input"] if cursor else option("--prompt")
        session = option("--resume" if cursor else "--session")
        short = task.startswith("The previous response was truncated")
        calls.append([provider, option("--model"), session, "decision" if short else "task"])
        if cursor and minute in (0, 61, 184):
            return subprocess.CompletedProcess(argv, 1, "", SIGN_IN)
        if cursor and minute == 183:
            reply = json.dumps(dict(type="error", message="response truncated by max_tokens", session_id="partial"))
            return subprocess.CompletedProcess(argv, 1, reply, "")
        if not cursor and minute == 62:
            return subprocess.CompletedProcess(argv, 1, "", "response truncated by max_tokens")

        amounts = Path(cwd) / "amounts.txt"
        if not cursor and minute == 0:
            amounts.write_text("17\n25\n", encoding="utf-8")
        summary = "pending result delivered" if short else "working"
        if cursor and "?? amounts.txt" in task and GOAL in task:
            summary = f"invoice total {sum(map(int, amounts.read_text(encoding='utf-8').split()))}"
        message = json.dumps({"status": "continue", "summary": summary})
        session = session or f"{provider}-{minute}"
        if cursor:
            reply = json.dumps(dict(type="result", subtype="success", session_id=session, result=message))
        else:
            reply = "\n".join((json.dumps(dict(role="assistant", content=message)),
                               json.dumps(dict(role="meta", type="session.resume_hint", session_id=session))))
        return subprocess.CompletedProcess(argv, 0, reply, "")

    def dispatch(state, prompt, directory, **kwargs):
        with patch("shutil.which", return_value=sys.executable):
            return unbound.invoke_kernel_turn(state, prompt, directory, command_runner=wire)

    timed_dispatch = partial(unbound.execute_kernel_turn_with_salvage, now=START + timedelta(minutes=minute),
                             installed_kernels={"cursor", "kimi"}, probe_peers=False)
    with patch.object(unbound, "execute_kernel_turn_with_salvage", timed_dispatch):
        record = unbound.run_unbound_turn(root / "state.json", kernel_runner=dispatch)
    return {"calls": calls, "reply": record["summary"]}


def observe(root):
    seed(root)
    original = ["cursor", MODEL, "original", "task"]
    trial = ["cursor", MODEL, "", "task"]
    fallback = ["kimi", "", "kimi-0", "task"]
    decision = ["kimi", "", "kimi-0", "decision"]
    partial = ["cursor", MODEL, "partial", "decision"]
    expected = {
        0: [original, ["kimi", "", "", "task"]], 5: [fallback], 61: [trial, fallback],
        62: [fallback, decision], 182: [decision], 183: [trial, partial], 184: [partial, fallback],
        365: [trial], 366: [["cursor", MODEL, "cursor-365", "task"]],
    }
    turns = {}
    for minute in expected:
        result = subprocess.run([sys.executable, __file__, str(root), str(minute)], capture_output=True,
                                text=True, check=True, timeout=30)
        turns[minute] = json.loads(result.stdout)
    passed = (all(turns[t]["calls"] == calls for t, calls in expected.items())
              and turns[182]["reply"] == "pending result delivered"
              and all(turns[t]["reply"] == "invoice total 42" for t in (365, 366)))
    return {"passed": passed, "observed": turns}


if __name__ == "__main__":
    if len(sys.argv) == 3:
        print(json.dumps(tick(Path(sys.argv[1]), int(sys.argv[2]))))
    else:
        with tempfile.TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
