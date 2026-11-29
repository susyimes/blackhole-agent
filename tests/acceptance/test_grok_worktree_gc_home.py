"""Grok's own worktree GC must see a home directory on Windows.

Harvested kernel stderr records ``auto worktree gc failed`` because neither
``$GROK_HOME`` nor ``$HOME`` is set. The controller environment has
``USERPROFILE`` and Grok does not read that variable, so session worktrees
are never collected.

Prints JSON with boolean passed and nonempty observed. Exit 0 for both met
and unmet outcomes.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import patch


def _launch(cwd: Path, output_dir: Path, **overrides: str | None) -> dict | None:
    from blackhole_agent.kernels.grok_cli import GrokCliKernel

    seen: dict[str, dict | None] = {}

    def runner(command, **kwargs):
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({"text": "ok", "stopReason": "EndTurn"}),
            stderr="",
        )

    with patch.dict(os.environ), patch("blackhole_agent.kernels.grok_cli.shutil.which", return_value="grok"):
        for key in ("HOME", "GROK_HOME", "USERPROFILE"):
            os.environ.pop(key, None)
        for key, value in overrides.items():
            if value is not None:
                os.environ[key] = value
        GrokCliKernel(command_runner=runner).run(
            "Collect session worktrees.",
            cwd=cwd,
            output_dir=output_dir,
            timeout_seconds=30,
        )
    env = seen.get("env")
    return env if isinstance(env, dict) else None


def _named(env: Mapping[str, str] | None, name: str) -> str:
    if env is None:
        return ""
    for key, value in env.items():
        if str(key).casefold() == name.casefold():
            return str(value or "").strip()
    return ""


def observe() -> tuple[bool, dict]:
    with tempfile.TemporaryDirectory(prefix="grok-home-") as temporary:
        root = Path(temporary)
        profile = root / "profile"
        preset = root / "preset-home"
        grok_home = root / "grok-home"
        missing = root / "missing-profile"
        profile.mkdir()
        preset.mkdir()
        grok_home.mkdir()
        filled = _launch(root, root / "filled", USERPROFILE=str(profile), HOME="")
        preserved = _launch(
            root,
            root / "preserved",
            USERPROFILE=str(profile),
            HOME=str(preset),
        )
        explicit = _launch(
            root,
            root / "explicit",
            USERPROFILE=str(profile),
            GROK_HOME=str(grok_home),
        )
        with patch.object(Path, "home", return_value=missing):
            absent = _launch(root, root / "absent", USERPROFILE=str(missing))

    filled_home = _named(filled, "HOME")
    preserved_home = _named(preserved, "HOME")
    explicit_home = _named(explicit, "HOME")
    explicit_grok_home = _named(explicit, "GROK_HOME")
    absent_home = _named(absent, "HOME")
    copied_process_env = _named(filled, "PATH") == _named(os.environ, "PATH")
    profile_home_filled = (
        filled_home == _named(filled, "USERPROFILE") == str(profile) and not _named(filled, "GROK_HOME")
    )
    explicit_home_preserved = preserved_home == str(preset)
    grok_home_preserved = explicit_grok_home == str(grok_home) and explicit_home == ""
    missing_profile_not_used = absent_home == ""
    passed = (
        copied_process_env
        and profile_home_filled
        and explicit_home_preserved
        and grok_home_preserved
        and missing_profile_not_used
    )
    observed = {
        "harvested_failure": "auto worktree gc failed error=neither $GROK_HOME nor $HOME is set",
        "profile_home_filled": profile_home_filled,
        "filled_home_is_profile": filled_home == str(profile),
        "process_env_copied": copied_process_env,
        "explicit_home_preserved": explicit_home_preserved,
        "grok_home_preserved": grok_home_preserved,
        "missing_profile_not_used": missing_profile_not_used,
    }
    return passed, observed


def main() -> int:
    try:
        passed, observed = observe()
    except Exception as error:  # noqa: BLE001 - unmet outcome must still print JSON
        passed = False
        observed = {"error": type(error).__name__, "detail": str(error)}
    print(json.dumps({"passed": bool(passed), "observed": observed}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
