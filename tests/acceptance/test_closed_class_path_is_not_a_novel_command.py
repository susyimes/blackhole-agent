# replay-input: tests/acceptance/test_closed_class_novel_symptom.py
"""Check which words in an archived Ruff command still surface in genesis fuel."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

HARVESTED = (
    "validation replay failed: & "
    "'C:\\Users\\svmes\\Documents\\Playground\\blackhole-agent\\.venv\\Scripts\\python.exe' "
    "-m ruff check src\\blackhole_agent\\failure_class_growth.py "
    "tests\\acceptance\\test_closed_class_novel_symptom.py "
    "reported exit 0 but controller replay got exit 1"
)
DIRECTORY = (
    "validation replay failed: & 'C:\\tools\\archivemarker\\python.exe' -m ruff "
    "reported exit 0 but controller replay got exit 1"
)
LEAF = (
    "validation replay failed: & 'C:\\tools\\uniquenode.exe' -m ruff "
    "reported exit 0 but controller replay got exit 1"
)
WORD = (
    "validation replay failed: quoted command leafmarker "
    "reported exit 0 but controller replay got exit 1"
)
COVERED = "fabricated-exit-code"
REPAIRED = "repaired-slot-88"
GATE = "marginal-gate-token"
OPEN = "open-class-slot-55"


def observe() -> tuple[bool, dict]:
    from functools import partial
    from runpy import run_path

    from blackhole_agent import failure_class_growth

    helpers = Path(failure_class_growth.__file__).resolve().parents[2] / "tests/acceptance"
    seed = partial(run_path(str(helpers / "test_closed_class_novel_symptom.py"))["_repo"],
                   class_id="validation_replay_failed", capability_id="capability.validation-replay-resilience",
                   structural_fix="Replay a bounded growth witness and ignore fabricated receipts.", closed=True)
    with tempfile.TemporaryDirectory(prefix="bh-path-symptom-") as directory:
        def render(name, evidence, **options):
            root = seed(Path(directory) / name, evidence=evidence, **options)
            return failure_class_growth.render_unclassified_growth_for_genesis(root)

        receipt = "validation replay failed: {} reported exit 0 but controller replay got exit 1"
        rendered = {
            "harvested": render("harvested", HARVESTED),
            "directory": render("directory", DIRECTORY),
            "leaf": render("leaf", LEAF),
            "word": render("word", WORD),
            "covered": render("covered", receipt.format(COVERED),
                              structural_fix=f"The closer already names {COVERED} and replays that command."),
            "repaired": render("repaired", receipt.format(f"quoted command {REPAIRED}"),
                               repair_goal=f"Repair the quoted command {REPAIRED} so controller replay matches the agent exit."),
            "gate": render("gate", f"marginal_value_gate: score 1 is below 2 {GATE}", class_id="milestone_rejected",
                           capability_id="capability.milestone-commit-resilience",
                           structural_fix="Stage porcelain paths and skip regenerable extracts."),
            "open": render("open", receipt.format(f"quoted command {OPEN}"), closed=False),
        }
    harvested_text = rendered["harvested"].casefold()
    observed = {
        "harvested_has_playground": "playground" in harvested_text,
        "harvested_has_checkout": "blackhole-agent" in harvested_text,
        "directory_has_marker": "archivemarker" in rendered["directory"].casefold(),
        "leaf_has_marker": "uniquenode" in rendered["leaf"].casefold(),
        "word_has_marker": "leafmarker" in rendered["word"].casefold(),
        "covered_has_marker": COVERED in rendered["covered"],
        "repaired_has_marker": REPAIRED in rendered["repaired"],
        "gate_has_marker": GATE in rendered["gate"],
        "open_has_marker": OPEN in rendered["open"],
        "harvested_text": rendered["harvested"][:240],
    }
    passed = (
        observed["harvested_has_playground"] is False
        and observed["harvested_has_checkout"] is False
        and observed["directory_has_marker"] is False
        and observed["leaf_has_marker"] is True
        and observed["word_has_marker"] is True
        and observed["covered_has_marker"] is False
        and observed["repaired_has_marker"] is False
        and observed["gate_has_marker"] is False
        and observed["open_has_marker"] is False
    )
    return passed, observed


def main() -> int:
    try:
        passed, observed = observe()
    except Exception as exc:  # noqa: BLE001 - unmet outcome must still exit 0
        passed = False
        observed = {"error": type(exc).__name__, "detail": str(exc)[:500]}
    print(json.dumps({"passed": passed, "observed": observed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
