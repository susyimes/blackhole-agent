"""Observe ordinary shell checks and standalone proof witnesses in real child processes."""

import json
import os
import sys
import tempfile
from pathlib import Path

from blackhole_agent.validation_replay import reproduce_resilient


def observe() -> dict:
    module = "blackhole_agent.capability_application_growth"
    message = f"{module} audit-proof  finished"
    inline = f'python -c "print(\'{message}\')"'
    proof = f"python -m {module} fixture-proof"
    chain = proof + ' && python -c "print(\'after-proof\')"'
    os.environ["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)))
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / "blackhole_agent"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "capability_application_growth.py").write_text(
            "import sys\nprint(sys.argv[1])\nsys.exit(7 if sys.argv[1].endswith('-proof') else 0)\n",
            encoding="utf-8",
        )
        claims = [{"command": command, "exit_code": 0} for command in (inline, chain, proof)]
        receipts = reproduce_resilient(root, claims, timeout=15)
    observed = {
        name: [receipt["reproduced_exit_code"], receipt["stdout_tail"].splitlines(), receipt["witnessed"]]
        for name, receipt in zip(("inline", "chain", "standalone"), receipts)
    }
    expected = {
        "inline": [0, [message], False], "chain": [7, ["fixture-proof"], False],
        "standalone": [0, ["fixture-verify"], True],
    }
    return {"passed": observed == expected, "observed": observed}


if __name__ == "__main__":
    try:
        print(json.dumps(observe()))
    except Exception as error:
        print(json.dumps({"passed": False, "observed": {"error": str(error)}}))
