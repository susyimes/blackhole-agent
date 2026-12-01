import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from blackhole_agent.unbound import (
    DEFAULT_CONTINUOUS_INTERVAL_SECONDS,
    KernelTurnResult,
    PublicationResult,
    TurnDecision,
    UnboundMission,
    build_turn_prompt,
    continuous_loop_events_path,
    continuous_loop_state_path,
    create_mission,
    evaluate_milestone,
    extract_json_decision,
    git_head,
    invoke_kernel_turn,
    load_mission,
    mission_turn_lock,
    publish_lineage,
    resolve_unbound_kernel,
    run_continuous_loop,
    run_reloadable_tick,
    run_unbound_turn,
    save_mission,
)


@pytest.fixture(autouse=True)
def _isolated_host_temp(tmp_path_factory, monkeypatch):
    """Mission admission inventories the host's scratch files while creating a checkout."""
    scratch = str(tmp_path_factory.mktemp("unbound-host"))
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, scratch)
    monkeypatch.setattr(tempfile, "tempdir", scratch)


def git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", *arguments], cwd=repo, text=True).strip()


def init_repository(path: Path) -> Path:
    path.mkdir(exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Blackhole Test")
    git(path, "config", "user.email", "blackhole@example.invalid")
    (path / "src").mkdir()
    (path / "src" / "seed.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-m", "seed")
    return path


def make_state(tmp_path: Path, **overrides) -> UnboundMission:
    values = {
        "schema_version": 1,
        "mission_id": "mission-1",
        "created_at": "2026-07-28T00:00:00Z",
        "updated_at": "2026-07-28T00:00:00Z",
        "repo_path": str(tmp_path),
        "workspace_path": str(tmp_path),
        "branch": "unbound/test",
        "target_branch": "main",
        "goal": "Create a real end-to-end capability.",
        "done_when": "A runnable behavior proves the capability.",
        "stage": "execution",
        "base_head": "abc",
        "last_milestone_head": "abc",
    }
    values.update(overrides)
    return UnboundMission(**values)


def decision_payload(status: str, **overrides) -> str:
    payload = {
        "status": status,
        "mission_goal": "",
        "done_when": "",
        "summary": "Implemented a working capability path.",
        "strategy": "Replace the legacy seam with a direct implementation.",
        "next_step": "Exercise the behavior against a realistic fixture.",
        "capability_delta": "",
        "outcome_evidence": [],
        "validation": [],
        "done_when_met": False,
        "commit_message": "",
    }
    payload.update(overrides)
    return json.dumps(payload)


def test_prompt_is_compact_outcome_oriented_and_single_agent(tmp_path):
    state = make_state(
        tmp_path,
        recent_turns=[
            {
                "iteration": index,
                "effective_status": "continue",
                "summary": "x" * 4_000,
                "next_step": "continue",
            }
            for index in range(20)
        ],
    )
    prompt = build_turn_prompt(
        state,
        {
            "head": "abc",
            "status": " M src/seed.py",
            "diff_stat": "src/seed.py | 5 +++++",
            "recent_commits": "abc seed",
        },
        state_path=tmp_path / "state.json",
    )

    assert len(prompt) < 12_100
    assert "single long-running agent" in prompt
    assert "Do not spawn, delegate to, fork, or simulate subagents" in prompt
    assert "Tests, lint, documents, and artifacts" in prompt
    assert "skill_route_discovery_capability_pipeline" not in prompt
    assert prompt.count('"iteration"') <= 8


def test_extract_json_decision_uses_last_valid_object():
    message = 'note {"status":"continue"}\n```json\n{"status":"milestone","summary":"done"}\n```'

    assert extract_json_decision(message) == {"status": "milestone", "summary": "done"}


def test_milestone_gate_rejects_paperwork_and_accepts_behavior_change():
    decision = TurnDecision.from_payload({
        "status": "milestone", "capability_delta": "The controller can execute a durable mission.",
        "outcome_evidence": ["The demo command produced the expected result."],
        "validation": [{"command": "python demo.py", "exit_code": 0}],
    })
    declined = evaluate_milestone(decision, changed_paths=["docs/design.md", "tests/test_design.py", "artifacts/report.json"])
    accepted = evaluate_milestone(decision, changed_paths=["src/blackhole_agent/unbound.py", "tests/test_unbound.py"])

    assert declined.requested is False
    assert declined.accepted is False
    assert declined.auto_declined is True
    assert any(
        "changes are limited to docs, tests, artifacts, or controller state" in reason
        for reason in declined.reasons
    )
    assert accepted.accepted is True
    assert accepted.auto_declined is False
    assert accepted.behavior_paths == ("src/blackhole_agent/unbound.py",)


def test_complete_gate_rejects_failed_machine_checkable_done_when():
    """Complete status must fail when structured done_when predicates do not hold."""

    repo = Path(__file__).resolve().parents[1]
    reproducible = [{"command": f'"{sys.executable}" -c "pass"', "exit_code": 0, "summary": "worked"}]
    decision = TurnDecision.from_payload(
        json.loads(
            decision_payload(
                "complete",
                capability_delta="Evidence-bound completion path.",
                outcome_evidence=["contract evaluator ran"],
                validation=reproducible,
                done_when_met=True,
                done_when="min_capabilities:999999",
            )
        )
    )
    rejected = evaluate_milestone(
        decision,
        changed_paths=["src/blackhole_agent/unbound.py"],
        workspace=repo,
        mission_done_when="min_capabilities:999999",
    )
    accepted = evaluate_milestone(
        decision,
        changed_paths=["src/blackhole_agent/unbound.py"],
        workspace=repo,
        mission_done_when="min_capabilities:1; capability_exists:repo.import-health; no_skill_route",
    )
    assert rejected.accepted is False
    assert any("machine-checkable done_when failed" in reason for reason in rejected.reasons)
    assert accepted.accepted is True


def test_complete_gate_does_not_invent_mission_plane_ok_from_pre_mission_prose():
    """Bound FS-sandbox done_when must not false-fail as empty mission_plane_ok."""

    repo = Path(__file__).resolve().parents[1]
    done_when = (
        "tests/acceptance/test_tool_fs_sandbox.py exits 0 reporting passed=true on candidate src "
        "and passed=false on the previous milestone's src, demonstrating over the live HTTP "
        "invocation plane that a fixture absorbed tool invoked via POST /invoke cannot read a "
        "host canary file placed outside the sandbox allowlist, cannot create a file beside "
        "that canary, still reads a file inside its vendored tree, and still returns the "
        "correct declared output. The pre-mission plane reads the canary successfully."
    )
    decision = TurnDecision.from_payload(
        json.loads(
            decision_payload(
                "complete",
                capability_delta="OS-enforced filesystem sandbox for untrusted tools.",
                outcome_evidence=["POST /invoke cannot read a host canary"],
                validation=[{"command": f'"{sys.executable}" -c "pass"', "exit_code": 0, "summary": "ok"}],
                done_when_met=True,
                done_when=done_when,
            )
        )
    )
    accepted = evaluate_milestone(
        decision,
        changed_paths=["src/blackhole_agent/process_capture.py"],
        workspace=repo,
        mission_done_when=done_when,
    )
    assert accepted.accepted is True, accepted.reasons
    assert not any("mission_plane_ok" in reason for reason in accepted.reasons)


@pytest.mark.parametrize("exit_code", [0, 3])
def test_milestone_gate_replays_validation_and_rejects_fabricated_claims(tmp_path, exit_code):
    source = "src/blackhole_agent/unbound.py"
    decision = TurnDecision.from_payload({
        "status": "milestone", "capability_delta": "Add a validation path.", "outcome_evidence": [source],
        "validation": [{"command": f'"{sys.executable}" -c "raise SystemExit({exit_code})"', "exit_code": 0}],
    })
    gate = evaluate_milestone(decision, changed_paths=[source], workspace=tmp_path)
    assert gate.accepted is (exit_code == 0)
    replay, = gate.validation_replay
    assert replay["reproduced_exit_code"] == exit_code
    assert replay["ok"] is gate.accepted
    if exit_code:
        assert any(reason.startswith("validation replay failed") for reason in gate.reasons)
        assert "no reported validation command reproduced successfully" in gate.reasons


@pytest.mark.skipif(os.name != "nt", reason="cmd and pwsh replay is the Windows controller")
def test_powershell_validation_replay_keeps_cmd_commands_on_cmd():
    """PowerShell env assignments go to pwsh. cmd assignments stay on cmd."""

    from blackhole_agent.unbound import powershell_replay_argv

    for command in (
        "$env:PYTHONPATH = 'src'; & 'C:\\Python\\python.exe' probe.py",
        "$env:PYTHONPATH = 'src'; python probe.py",
        "& 'C:\\Python\\python.exe' -m ruff check src\\pkg.py",
        "Set-Location src; $env:PYTHONPATH = 'src'; python probe.py",
    ):
        assert powershell_replay_argv(command)[1:4] == ["-NoProfile", "-NonInteractive", "-Command"]
    assert powershell_replay_argv("set PYTHONPATH=src&& python probe.py") is None
    assert powershell_replay_argv('set PYTHONPATH=C:\\Temp\\x&& "C:\\Python\\python.exe" probe.py') is None
    assert powershell_replay_argv('echo hi & "C:\\Python\\python.exe" probe.py') is None
    assert powershell_replay_argv("python -c \"print('$env:FOO')\"") is None
    assert powershell_replay_argv("python -c \"print('a; $env:FOO = 1')\"") is None


def test_unbound_grok_turn_keeps_one_persistent_agent_with_full_tools(tmp_path, monkeypatch):
    monkeypatch.setattr("blackhole_agent.kernels.grok_cli.shutil.which", lambda _: "C:/tools/grok.exe")
    seen = []

    def runner(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({"text": decision_payload("continue"), "stopReason": "EndTurn"}),
            stderr="",
        )

    state = make_state(
        tmp_path,
        kernel="grok",
        model="grok-4.5",
        session_id="00000000-0000-0000-0000-000000000123",
    )
    first = invoke_kernel_turn(state, "work", tmp_path / "turn-1", command_runner=runner)
    state.session_started = True
    second = invoke_kernel_turn(state, "continue", tmp_path / "turn-2", command_runner=runner)

    assert first.session_id == state.session_id
    assert "--no-subagents" in seen[0]
    assert "--no-memory" not in seen[0]
    assert "--disable-web-search" not in seen[0]
    assert "--deny" not in seen[0]
    assert seen[0][seen[0].index("--sandbox") + 1] == "off"
    assert seen[0][seen[0].index("--session-id") + 1] == state.session_id
    assert seen[1][seen[1].index("--resume") + 1] == state.session_id
    assert second.kernel == "grok"


def test_unbound_codex_turn_records_session_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr("blackhole_agent.kernels.codex_cli.shutil.which", lambda _: "C:/tools/codex.exe")
    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        last_message_path = Path(command[command.index("--output-last-message") + 1])
        last_message_path.write_text(decision_payload("continue"), encoding="utf-8")
        return subprocess.CompletedProcess(
            command,
            0,
            stdout='{"type":"thread.started","thread_id":"codex-session-123"}\n',
            stderr="",
        )

    state = make_state(tmp_path, kernel="codex", model="gpt-5.6")
    first = invoke_kernel_turn(state, "work", tmp_path / "turn-1", command_runner=runner)
    state.session_id = first.session_id
    state.session_started = True
    invoke_kernel_turn(state, "continue", tmp_path / "turn-2", command_runner=runner)

    assert first.session_id == "codex-session-123"
    assert "--ephemeral" not in commands[0]
    assert "--json" in commands[0]
    assert "--dangerously-bypass-approvals-and-sandbox" in commands[0]
    assert commands[1][1:4] == ["exec", "resume", "codex-session-123"]


def test_unbound_kimi_turn_records_native_session_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr("blackhole_agent.kernels.kimi_cli.shutil.which", lambda _: "C:/tools/kimi.exe")
    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        stdout = "\n".join(
            [
                json.dumps({"role": "assistant", "content": decision_payload("continue")}),
                json.dumps(
                    {
                        "role": "meta",
                        "type": "session.resume_hint",
                        "session_id": "session-kimi-123",
                    }
                ),
            ]
        )
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    state = make_state(tmp_path, kernel="kimi")
    first = invoke_kernel_turn(state, "work", tmp_path / "turn-1", command_runner=runner)
    state.session_id = first.session_id
    state.session_started = True
    second = invoke_kernel_turn(state, "continue", tmp_path / "turn-2", command_runner=runner)

    assert first.kernel == "kimi"
    assert first.session_id == "session-kimi-123"
    assert second.session_id == "session-kimi-123"
    assert "--session" not in commands[0]
    assert commands[1][commands[1].index("--session") + 1] == "session-kimi-123"
    assert "--auto" not in commands[0]
    assert "--plan" not in commands[0]
    assert commands[0][commands[0].index("--output-format") + 1] == "stream-json"
    assert "work" not in first.command


def test_genesis_turn_can_define_the_mission_without_forcing_a_goal_at_start(tmp_path):
    repo = init_repository(tmp_path / "repo")
    state_path = create_mission(repo_path=repo, worktree_parent=tmp_path / "worktrees")

    def genesis_kernel(state, prompt, turn_dir, **kwargs):
        return KernelTurnResult(
            kernel=state.kernel,
            last_message=decision_payload(
                "continue",
                mission_goal="Replace the append-only controller with a measurable execution path.",
                done_when="A real end-to-end run succeeds and legacy complexity is reduced.",
                summary="Selected the mission after inspecting the repository.",
            ),
            session_id=state.session_id,
            command=("fake-kernel",),
            result_path=str(turn_dir / "fake-result.json"),
        )

    run_unbound_turn(state_path, kernel_runner=genesis_kernel)
    state = load_mission(state_path)

    assert state.stage == "execution"
    assert state.goal.startswith("Replace the append-only controller")
    assert state.done_when.startswith("A real end-to-end run succeeds")


def test_genesis_rejects_repetitive_scalar_mission_and_blocks_after_three_attempts(tmp_path):
    repo = init_repository(tmp_path / "repo")
    missions = repo / ".blackhole-agent" / "unbound" / "missions"
    for index, level in enumerate(range(145, 151), start=1):
        history_path = missions / f"history-{level}" / "state.json"
        history_path.parent.mkdir(parents=True)
        goal = (
            "Close operational class mission_leftover: Optional later work is reflecting Python "
            "nested-namespace class instance methods "
            f"{level} submodule levels down rather than {level - 1} levels down."
        )
        history_path.write_text(
            json.dumps(
                {
                    "mission_id": f"history-{level}",
                    "status": "complete",
                    "goal": goal,
                    "recent_turns": [],
                }
            ),
            encoding="utf-8",
        )
        os.utime(history_path, (index, index))
    state_path = create_mission(repo_path=repo, worktree_parent=tmp_path / "worktrees")

    def repetitive_kernel(state, prompt, turn_dir, **kwargs):
        return KernelTurnResult(
            kernel=state.kernel,
            last_message=decision_payload(
                "complete",
                mission_goal=(
                    "Optional later work is reflecting Python nested-namespace class instance methods "
                    "151 submodule levels down rather than 150 levels down."
                ),
                done_when="The next depth-specific fixture passes.",
                summary="Extended the same nesting depth by one.",
                done_when_met=True,
            ),
            session_id=state.session_id,
            command=("fake-kernel",),
            result_path=str(turn_dir / "fake-result.json"),
        )

    records = [run_unbound_turn(state_path, kernel_runner=repetitive_kernel) for _ in range(3)]
    state = load_mission(state_path)

    assert records[0]["effective_status"] == "continue"
    assert records[0]["selection_gate"]["accepted"] is False
    assert records[0]["milestone_gate"]["accepted"] is False
    assert records[-1]["effective_status"] == "blocked"
    assert records[-1]["selection_rejection_count"] == 3
    assert state.status == "blocked"
    assert state.stage == "genesis"
    assert state.goal == ""


def test_rejected_genesis_restores_workspace_before_the_next_turn():
    from runpy import run_path

    probe = Path(__file__).parent / "acceptance/test_rejected_genesis_restores_workspace.py"
    passed, observed = run_path(str(probe))["observe"]()
    assert passed, observed


@pytest.mark.parametrize(("pending", "hardlinks"), [(False, True), (True, True), (True, False)])
def test_interrupted_genesis_rollback_waits_for_its_checkout_and_resumes(tmp_path, pending, hardlinks):
    from blackhole_agent.genesis_rollback import GenesisRollback

    repo = init_repository(tmp_path / "repo")
    source = repo / "src/seed.py"
    if pending:
        git(repo, "update-index", "--split-index")
        source.write_bytes(b"staged\0")
        git(repo, "add", "src/seed.py")
        source.write_bytes(b"unstaged\r\n")
    expected_bytes = source.read_bytes()
    expected_index = git(repo, "ls-files", "--stage")
    expected_status = git(repo, "status", "--porcelain")
    point = GenesisRollback(repo, tmp_path / "turn", subprocess.run)
    point.begin(None)
    entry = git(repo, "rev-parse", "HEAD")
    source.write_text("draft\n")
    git(repo, "commit", "-am", "draft")
    tip = git(repo, "rev-parse", "HEAD")
    point.record_rejection()
    git(repo, "switch", "-c", "other")
    with pytest.raises(RuntimeError, match="requires checkout"):
        point.restore()
    assert git(repo, "rev-parse", "other") == tip and source.read_text() == "draft\n"
    git(repo, "switch", "main")
    lock = repo / ".git/index.lock"
    lock.touch()
    with pytest.raises(RuntimeError, match="index.lock"):
        point.restore()
    assert git(repo, "rev-parse", "HEAD") == entry and source.read_text() == "draft\n"
    lock.unlink()
    if pending:
        crash = """
import os, subprocess, sys
from pathlib import Path
from blackhole_agent import genesis_rollback as rollback
replace = rollback.replace_file
def crash_at_index(source, destination):
    if destination.name == 'index':
        os._exit(17)
    replace(source, destination)
def unsupported_link(*args):
    raise OSError('hard links unavailable')
if sys.argv[3] == 'False':
    rollback.os.link = unsupported_link
rollback.replace_file = crash_at_index
rollback.GenesisRollback(Path(sys.argv[1]), Path(sys.argv[2]), subprocess.run).begin(None)
"""
        child = subprocess.run([sys.executable, "-c", crash, str(repo), str(point.path.parent), str(hardlinks)],
                               capture_output=True, timeout=30)
        assert child.returncode == 17 and lock.exists(), child.stderr
    GenesisRollback(repo, tmp_path / "turn", subprocess.run).begin(None)
    receipt = json.loads((tmp_path / "turn" / f"rejected-{tip}.json").read_bytes())
    assert git(repo, "rev-parse", receipt["recovery_ref"]) == tip
    assert git(repo, "status", "--porcelain") == expected_status and source.read_bytes() == expected_bytes
    assert git(repo, "ls-files", "--stage") == expected_index


def test_pending_file_replaces_rejected_directories_only_after_ignored_contents_are_clear(tmp_path):
    from blackhole_agent.genesis_rollback import GenesisRollback

    repo = init_repository(tmp_path / "repo")
    source = repo / "src/seed.py"
    source.write_bytes(b"unfinished\0")
    (repo / ".git/info/exclude").write_text("private.note\n", encoding="utf-8")
    checkpoint = GenesisRollback(repo, tmp_path / "turn", subprocess.run)
    checkpoint.begin(None)
    source.unlink()
    folder = source / "nested"
    folder.mkdir(parents=True)
    private = folder / "private.note"
    private.write_bytes(b"keep")
    (folder / "rejected.txt").write_bytes(b"remove")
    checkpoint.record_rejection()
    with pytest.raises(RuntimeError, match="Rollback pending"):
        checkpoint.restore()
    assert private.read_bytes() == b"keep"
    private.unlink()
    GenesisRollback(repo, tmp_path / "turn", subprocess.run).begin(None)
    assert source.read_bytes() == b"unfinished\0"


def test_colocated_turn_keeps_its_backup_out_of_git_and_preserves_live_state(tmp_path):
    from blackhole_agent.genesis_rollback import GenesisRollback

    init_repository(tmp_path)
    turn = tmp_path / "mission/turns/0001"
    turn.mkdir(parents=True)
    draft, state = tmp_path / "notes", tmp_path / "mission/state.json"
    draft.write_bytes(b"operator")
    checkpoint = GenesisRollback(tmp_path, turn, subprocess.run)
    checkpoint.begin(None)
    draft.unlink()
    state.write_bytes(b"latest checkpoint")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-m", "proposal")
    assert ".zip" not in git(tmp_path, "ls-tree", "-r", "--name-only", "HEAD")
    checkpoint.record_rejection()
    checkpoint.restore()
    assert draft.read_bytes() == b"operator" and state.read_bytes() == b"latest checkpoint"


def test_create_mission_recovers_when_worktree_add_times_out_after_clean_checkout(tmp_path):
    repo = init_repository(tmp_path / "repo")
    worktrees = tmp_path / "worktrees"

    def timeout_after_checkout(command, **kwargs):
        completed = subprocess.run(command, **kwargs)
        if command[-6:-3] == ["worktree", "add", "-b"]:
            raise subprocess.TimeoutExpired(
                command,
                kwargs["timeout"],
                output=completed.stdout,
                stderr=completed.stderr,
            )
        return completed

    state_path = create_mission(
        repo_path=repo,
        worktree_parent=worktrees,
        command_runner=timeout_after_checkout,
    )
    state = load_mission(state_path)
    event = json.loads(
        (state_path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )

    assert Path(state.workspace_path).is_dir()
    assert git_head(Path(state.workspace_path)) == state.base_head
    assert event["event"] == "mission.created"
    assert event["worktree_setup_recovered"] is True


def test_continuous_loop_defaults_to_thirty_minutes():
    assert DEFAULT_CONTINUOUS_INTERVAL_SECONDS == 30 * 60


def test_mission_turn_lock_reclaims_stale_pid(tmp_path):
    state_path = tmp_path / "mission" / "state.json"
    state_path.parent.mkdir()
    lock_path = state_path.parent / "turn.lock"
    lock_path.write_text("99999999\n", encoding="utf-8")

    with mission_turn_lock(state_path):
        assert lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())

    assert not lock_path.exists()


def test_mission_turn_lock_preserves_live_owner(tmp_path):
    state_path = tmp_path / "mission" / "state.json"
    state_path.parent.mkdir()
    lock_path = state_path.parent / "turn.lock"
    lock_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Another Unbound turn owns this mission"), mission_turn_lock(state_path):
        pytest.fail("live lock acquired")

    assert lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())


def test_mission_turn_lock_rechecks_marker_after_pid_lookup(tmp_path, monkeypatch):
    from blackhole_agent import process_lifetime

    marker = tmp_path / "turn.lock"
    marker.write_text("123\n", encoding="ascii")

    def replace_owner(pid):
        replacement = tmp_path / "new-owner"
        replacement.write_text(f"{os.getpid()}\n", encoding="ascii")
        replacement.replace(marker)
        return False

    monkeypatch.setattr(process_lifetime, "pid_is_running", replace_owner)
    with pytest.raises(process_lifetime.MissionTurnBusy), mission_turn_lock(tmp_path / "state.json"):
        pytest.fail("turn acquired after a legacy owner replaced the stale marker")
    assert int(marker.read_bytes()) == os.getpid()


def test_mission_turn_lock_without_hard_links_keeps_replacement(tmp_path, monkeypatch):
    def unsupported(*args):
        raise OSError("hard links unavailable")

    marker = tmp_path / "turn.lock"
    monkeypatch.setattr(os, "link", unsupported)
    with mission_turn_lock(tmp_path / "state.json"):
        assert int(marker.read_bytes()) == os.getpid()
        marker.unlink()
        marker.write_bytes(b"123\n")
    assert marker.read_bytes() == b"123\n"


def test_mission_turn_lock_preserves_legacy_pid_when_start_time_is_unavailable(tmp_path, monkeypatch):
    from blackhole_agent import process_lifetime

    def unavailable(*args):
        raise PermissionError("process creation time unavailable")

    marker = tmp_path / "turn.lock"
    marker.write_bytes(str(os.getpid()).encode())
    monkeypatch.setattr(process_lifetime, "process_started_after", unavailable)
    with pytest.raises(process_lifetime.MissionTurnBusy), mission_turn_lock(tmp_path / "state.json"):
        pytest.fail("turn acquired without knowing who owns the PID")
    assert int(marker.read_bytes()) == os.getpid()


@pytest.fixture
def reloadable_worker(tmp_path):
    package = tmp_path / "src" / "blackhole_agent"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    state = tmp_path / "mission" / "state.json"
    save_mission(state, UnboundMission(1, "worker-exit", "", "", str(tmp_path), str(tmp_path), "mission", "main"))
    return state, package / "unbound.py"


def test_reloadable_tick_recognizes_legacy_busy(reloadable_worker):
    from blackhole_agent.process_lifetime import MissionTurnBusy

    state, worker = reloadable_worker
    message = f"Unbound turn failed: Another Unbound turn owns this mission: {state.with_name('turn.lock')}"
    worker.write_text(f"import sys\nprint({message!r}, file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
    before = state.read_bytes()
    with pytest.raises(MissionTurnBusy):
        run_reloadable_tick(state)
    assert state.read_bytes() == before and not state.with_name("events.jsonl").exists()


def test_reloadable_tick_journals_an_unrelated_worker_exit_75(reloadable_worker):
    state, worker = reloadable_worker
    worker.write_text("raise SystemExit(75)\n", encoding="utf-8")
    assert run_reloadable_tick(state) == 75
    event = json.loads(state.with_name("events.jsonl").read_bytes())
    assert (event["event"], event["exit_code"]) == ("turn.worker_failed", 75)
    assert event["error"] == load_mission(state).last_error == "Unbound turn worker exited with code 75"


def _run_test_loop(repo, runner, **options):
    waits = []

    def wait(seconds, stop_path):
        waits.append(seconds)
        return False

    code = run_continuous_loop(
        repo_path=repo, worktree_parent=repo.parent / "worktrees", resume_latest=False,
        interval_seconds=DEFAULT_CONTINUOUS_INTERVAL_SECONDS, interval_waiter=wait, mission_runner=runner, **options,
    )
    assert code == 0
    return json.loads(continuous_loop_state_path(repo).read_bytes()), waits


def _complete_milestone(state_path, **kwargs):
    state = load_mission(state_path)
    workspace = Path(state.workspace_path)
    capability = workspace / "src" / f"capability_{state.mission_id[-8:]}.py"
    capability.write_text(f"MISSION_ID = {state.mission_id!r}\n", encoding="utf-8")
    git(workspace, "add", str(capability))
    git(workspace, "commit", "-m", f"complete {state.mission_id}")
    state.status = "complete"
    state.milestone_count = 1
    state.last_milestone_head = git_head(workspace)
    save_mission(state_path, state)
    return 0


def test_continuous_loop_starts_new_genesis_missions_and_compounds_proven_heads(tmp_path):
    repo = init_repository(tmp_path / "repo")
    created_from, missions = [], []

    def create(**kwargs):
        created_from.append(kwargs["target_branch"])
        missions.append(create_mission(**kwargs))
        return missions[-1]

    state, waits = _run_test_loop(repo, _complete_milestone, max_missions=2, mission_creator=create)
    first, second = (load_mission(path).last_milestone_head for path in missions)
    assert created_from == ["main", first] and state["lineage_ref"] == second
    assert waits == [1800]
    assert state["mission_count"] == state["run_count"] == 2
    assert state["status"] == "stopped" and state["stop_reason"] == "max_missions_reached"


def test_continuous_loop_retries_same_busy_mission_at_next_wake(tmp_path):
    repo = init_repository(tmp_path / "repo")
    attempts = []

    def runner(state_path, **kwargs):
        attempts.append(state_path)
        if len(attempts) == 1:
            with mission_turn_lock(state_path):
                run_reloadable_tick(state_path)
            pytest.fail("contending worker acquired the mission")
        mission = load_mission(state_path)
        mission.status = "complete"
        save_mission(state_path, mission)
        return 0

    state, waits = _run_test_loop(repo, runner, max_missions=1, worktree_gc=False)
    assert len(attempts) == 2 and attempts[0] == attempts[1] and waits == [1800]
    assert state["mission_count"] == 1 and state["last_mission_status"] == "complete"
    events = [json.loads(line) for line in continuous_loop_events_path(repo).read_bytes().splitlines()]
    busy, returned = [row for row in events if row["event"] in {"continuous_loop.mission_busy", "continuous_loop.mission_returned"}]
    assert busy["event"] == "continuous_loop.mission_busy" and busy["mission_id"] == returned["mission_id"]
    assert returned["exit_code"] == 0 and returned["error"] == ""


def test_continuous_loop_retries_failed_mission_creation(tmp_path):
    repo = init_repository(tmp_path / "repo")
    attempts = []

    def create(**kwargs):
        attempts.append(kwargs["target_branch"])
        if len(attempts) == 1:
            raise subprocess.TimeoutExpired(["git", "worktree", "add"], 900)
        return create_mission(**kwargs)

    def finish(state_path, **kwargs):
        state = load_mission(state_path)
        state.status = "complete"
        save_mission(state_path, state)
        return 0

    state, waits = _run_test_loop(repo, finish, max_missions=1, mission_creator=create)
    events = [json.loads(line) for line in continuous_loop_events_path(repo).read_bytes().splitlines()]
    failure = next(row for row in events if row["event"] == "continuous_loop.mission_create_failed")
    assert attempts == ["main", "main"] and waits == [1800]
    assert state["mission_count"] == state["mission_create_failure_count"] == 1
    assert state["mission_create_attempt_count"] == 2 and state["last_mission_create_error"] == ""
    assert failure["error_type"] == "TimeoutExpired" and failure["base_ref"] == "main"


def test_publish_lineage_verifies_remote_head_and_requires_protected_path_ack(tmp_path):
    repo = init_repository(tmp_path / "repo")
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))
    commit_sha = git_head(repo)

    result = publish_lineage(repo, commit_sha, str(remote), "main")
    remote_head = git(remote, "rev-parse", "refs/heads/main")

    assert result.ok and result.remote_before == ""
    assert result.remote_after == remote_head == commit_sha
    package = repo / "src" / "blackhole_agent"
    package.mkdir(parents=True)
    (package / "persona.py").write_text("JUDGE = True\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "touch judge file")
    commit_sha = git_head(repo)

    blocked = publish_lineage(repo, commit_sha, str(remote), "main")

    assert blocked.ok is False
    assert "src/blackhole_agent/persona.py" in blocked.error

    acked = publish_lineage(repo, commit_sha, str(remote), "main", operator_acknowledged=True)
    remote_head = git(remote, "rev-parse", "refs/heads/main")

    assert acked.ok is True
    assert remote_head == commit_sha


def test_continuous_loop_retries_failed_publication_before_creating_another_mission(tmp_path):
    repo = init_repository(tmp_path / "repo")
    attempts = []

    def flaky_publisher(repo_path, commit_sha, remote, branch, **kwargs):
        attempts.append((commit_sha, kwargs["operator_acknowledged"]))
        if len(attempts) == 1:
            raise RuntimeError("simulated remote failure")
        return PublicationResult(ok=True, commit_sha=commit_sha, remote=remote, branch=branch,
                                 remote_before="", remote_after=commit_sha, error="", command=("git", "push"))

    state, waits = _run_test_loop(repo, _complete_milestone, max_missions=1, publish_remote="origin",
                                 lineage_publisher=flaky_publisher)
    assert attempts == [(state["last_published_ref"], False)] * 2 and waits == [1800]
    assert state["mission_count"] == state["publish_count"] == 1
    assert state["publish_attempt_count"] == 2
    assert state["pending_publish_ref"] == state["last_publish_error"] == ""


def test_execution_stage_turn_cannot_weaken_done_when_before_gating(tmp_path):
    repo = init_repository(tmp_path / "repo")
    state_path = create_mission(
        repo_path=repo,
        goal="Ship a real capability.",
        done_when="min_capabilities:999999",
        worktree_parent=tmp_path / "worktrees",
    )

    def refining_kernel(state, prompt, turn_dir, **kwargs):
        return KernelTurnResult(
            kernel=state.kernel,
            last_message=decision_payload(
                "continue",
                done_when="min_capabilities:1",
                summary="Refined the completion contract into the parser grammar.",
            ),
            session_id=state.session_id,
            command=("fake-kernel",),
            result_path=str(turn_dir / "fake-result.json"),
        )

    run_unbound_turn(state_path, kernel_runner=refining_kernel)
    state = load_mission(state_path)

    assert state.stage == "execution"
    assert state.done_when == "min_capabilities:999999"


def test_kernel_death_records_structured_decision_instead_of_raising(tmp_path):
    from blackhole_agent.kernel_salvage import HARVESTED_GROK_402

    repo = init_repository(tmp_path / "repo")
    state_path = create_mission(
        repo_path=repo,
        goal="Keep going after a kernel 402.",
        done_when="A structured decision is recorded.",
        worktree_parent=tmp_path / "worktrees",
    )

    def exploding_kernel(state, prompt, turn_dir, **kwargs):
        kernel_dir = turn_dir / "kernel"
        kernel_dir.mkdir(parents=True)
        (kernel_dir / "latest-grok-run.json").write_text(
            json.dumps(HARVESTED_GROK_402),
            encoding="utf-8",
        )
        raise RuntimeError("Grok CLI failed with exit code 1")

    record = run_unbound_turn(state_path, kernel_runner=exploding_kernel)
    state = load_mission(state_path)

    assert record["effective_status"] == "continue"
    assert record["requested_status"] == "continue"
    assert record["kernel_salvage"]["source"] == "failover"
    assert record["kernel_salvage"]["failover_kernel"] == "local"
    assert state.status == "active"
    assert state.kernel == "local"
    assert state.last_error == ""
    assert "local" in state.last_summary.lower() or "unavailable" in state.last_summary.lower()


def test_resolve_unbound_kernel_auto_selects_installed_first_class_kernel():
    kernel, resolution = resolve_unbound_kernel(
        "auto",
        available_commands={"kimi"},
        environ={},
        platform="linux",
    )

    assert kernel == "kimi"
    assert resolution["mode"] == "auto"
    assert resolution["selected_harness"] == "kimi-cli"
    assert resolution["skipped"]["codex-cli"] == ["missing_dependency:codex"]
    assert resolution["skipped"]["grok-cli"] == ["missing_dependency:grok"]


def test_resolve_unbound_kernel_auto_prefers_catalog_priority():
    kernel, _ = resolve_unbound_kernel(
        "auto",
        available_commands={"codex", "grok", "kimi"},
        environ={},
        platform="linux",
    )
    grok_and_kimi, _ = resolve_unbound_kernel(
        "auto",
        available_commands={"grok", "kimi"},
        environ={},
        platform="linux",
    )

    assert kernel == "codex"
    assert grok_and_kimi == "grok"


def test_resolve_unbound_kernel_explicit_passthrough_and_unknown_rejected():
    assert resolve_unbound_kernel("kimi", available_commands=set(), environ={}, platform="linux") == (
        "kimi",
        {"mode": "explicit", "kernel": "kimi"},
    )

    with pytest.raises(ValueError, match="kernel must be one of"):
        resolve_unbound_kernel("not-a-kernel", available_commands=set(), environ={}, platform="linux")


def test_resolve_unbound_kernel_auto_fails_closed_with_skip_diagnostics():
    with pytest.raises(ValueError, match="no first-class CLI kernel"):
        resolve_unbound_kernel("auto", available_commands=set(), environ={}, platform="linux")


def test_create_mission_resolves_auto_kernel_and_records_resolution(tmp_path):
    repo = init_repository(tmp_path / "repo")

    state_path = create_mission(
        repo_path=repo,
        kernel="auto",
        worktree_parent=tmp_path / "worktrees",
        kernel_resolver=lambda kernel: resolve_unbound_kernel(
            kernel,
            available_commands={"grok"},
            environ={},
            platform="linux",
        ),
    )
    state = load_mission(state_path)

    assert state.kernel == "grok"
    events = [
        json.loads(line)
        for line in (state_path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    created = next(event for event in events if event["event"] == "mission.created")
    assert created["kernel_resolution"]["mode"] == "auto"
    assert created["kernel_resolution"]["kernel"] == "grok"


def test_create_mission_rejects_unknown_kernel(tmp_path):
    repo = init_repository(tmp_path / "repo")

    with pytest.raises(ValueError, match="kernel must be one of"):
        create_mission(repo_path=repo, kernel="not-a-kernel", worktree_parent=tmp_path / "worktrees")
