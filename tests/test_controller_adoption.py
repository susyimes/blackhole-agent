"""Controller checkout adoption follows a published fast-forward."""

from pathlib import Path

import pytest

from blackhole_agent.controller_adoption import (
    adopt_published_controller,
    adopt_remote_controller,
    commands_use_reset,
    import_checkout_attribute,
    storage_gate_needs_reimport,
)
from blackhole_agent.unbound import create_mission, load_mission
from tests.acceptance.test_controller_adopts_published_checkout import git, observe, prepare_checkout


def test_storage_gate_reimports_when_publication_already_fast_forwarded() -> None:
    already = {"moved": False, "reason": "already_current", "adopted": True}
    assert storage_gate_needs_reimport(already, loaded_sha="old", checkout_sha="new") is True
    assert storage_gate_needs_reimport(already, loaded_sha="", checkout_sha="new") is True
    assert storage_gate_needs_reimport(already, loaded_sha="same", checkout_sha="same") is False
    assert storage_gate_needs_reimport({"moved": True}, loaded_sha="same", checkout_sha="same") is True
    assert storage_gate_needs_reimport(already, loaded_sha="old", checkout_sha="") is False


@pytest.fixture
def controller(tmp_path):
    repo = tmp_path / "controller"
    return repo, prepare_checkout(repo)


@pytest.mark.parametrize("remote", [False, True], ids=["published", "origin-main"])
def test_clean_checkout_adopts_published_marker(controller, remote):
    repo, published = controller
    report = adopt_remote_controller(repo) if remote else adopt_published_controller(repo, published)
    assert report["adopted"] is report["moved"] is True
    assert report["reason"] == "fast_forward" and report["head_after"] == published
    assert report["reset_used"] is False and commands_use_reset(report) is False
    imported = import_checkout_attribute(repo, "published_marker", "VALUE")
    assert imported["ok"] is True and imported["value"] == "published"


@pytest.mark.parametrize("case", ["dirty", "diverged"])
def test_dirty_checkout_and_diverged_commit_stay(tmp_path, case):
    passed, observed = observe(tmp_path / case, case, adopt_published_controller)
    assert passed, observed


def test_create_mission_adopts_origin_main_before_the_worktree(tmp_path, controller, monkeypatch):
    repo, published = controller
    for name in ("HOME", "USERPROFILE", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    state = load_mission(create_mission(
        repo_path=repo, goal="Adopt the published controller checkout.", done_when="The checkout reads the published marker.",
        worktree_parent=tmp_path / "worktrees", kernel_resolver=lambda kernel: (kernel, {"mode": "test", "kernel": kernel}),
    ))
    assert git(repo, "rev-parse", "HEAD") == state.base_head == published
    for checkout in (repo, Path(state.workspace_path)):
        assert (checkout / "src/published_marker.py").read_text(encoding="utf-8") == 'VALUE = "published"\n'
