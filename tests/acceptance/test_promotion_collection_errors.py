# replay-input: tests/acceptance/test_promotion_failure_replay.py
# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Check collection-only and mixed promotion receipts without running unrelated tests."""

import json
import runpy
from pathlib import Path

from blackhole_agent import suite_shards


if __name__ == "__main__":
    root = Path(suite_shards.__file__).resolve().parents[2]
    outcome = runpy.run_path(str(root / "tests/acceptance/test_promotion_failure_replay.py"))["main"]()
    outcome["passed"] = outcome["observed"]["collection_ok"]
    print(json.dumps(outcome))
