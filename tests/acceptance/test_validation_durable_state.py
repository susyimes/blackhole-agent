"""A validation batch can generate and consume a quote without changing the checkout."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import blackhole_agent
from blackhole_agent.durable_state import OVERLAY_ENV, worktree_overlay_key
from blackhole_agent.unbound import reproduce_validation


def observe(root):
    workspace = root / "mission"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    quote = Path("artifacts/quote.json")
    inherited = root / "controller"
    for base, value in ((workspace, 100), (inherited / worktree_overlay_key(workspace), 999)):
        (base / quote).parent.mkdir(parents=True)
        (base / quote).write_text(json.dumps({"rate": value}), encoding="ascii")
    (workspace / "checkout_quote.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "from blackhole_agent.capability_compounder import atomic_write_json\n"
        "from blackhole_agent.durable_state import durable_read_path\n"
        "quote = Path('artifacts/quote.json')\n"
        "rate = json.loads(durable_read_path(quote).read_text())['rate']\n"
        "if sys.argv[1] == 'calculate': atomic_write_json(quote, {'rate': rate + 25})\n"
        "print(rate)\nsys.exit(9 if sys.argv[1] == 'reject' else 0)\n", encoding="ascii",
    )
    quote_args = subprocess.list2cmdline if os.name == "nt" else shlex.join
    claims = tuple({"command": quote_args([sys.executable, "checkout_quote.py", phase]), "exit_code": 0}
                   for phase in ("calculate", "read", "reject"))
    source = Path(blackhole_agent.__file__).parents[1]
    with patch.dict(os.environ, {OVERLAY_ENV: str(inherited), "PYTHONPATH": str(source)}):
        batches = [reproduce_validation(workspace, claims, timeout=10) for _ in range(2)]
    runs = [[(row["reproduced_exit_code"], row["stdout_tail"].strip(), row["ok"]) for row in batch]
            for batch in batches]
    original = json.loads((workspace / quote).read_text())["rate"]
    controller = json.loads((inherited / worktree_overlay_key(workspace) / quote).read_text())["rate"]
    passed = runs == [[(0, "100", True), (0, "125", True), (9, "125", False)]] * 2
    return {"passed": passed and (original, controller) == (100, 999),
            "observed": {"batches": runs, "checkout_quote": original, "controller_quote": controller}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-validation-state-") as directory:
        print(json.dumps(observe(Path(directory))))
