# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Find the release that changed an invoice using the scheduled report from a real Git repository."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock, patch
from xml.etree import ElementTree

APPLICATION = """from pathlib import Path

def total(region):
    rate = int((Path(__file__).resolve().parents[1] / 'rates' / region).read_text())
    return 1250 + 1250 * rate // 100
"""
ORDER = """# replay-input: rates
import json, os
from invoice import total
cents = total({region!r})
with open(os.environ['BLACKHOLE_TEST_ORDER_LOG'], 'a', encoding='ascii') as stream:
    print({region!r}, cents, file=stream)
print(json.dumps({{'passed': cents == 1350, 'observed': {{'cents': cents}}}}))
"""
INTERRUPT = """import os, runpy, sys
sys.path.insert(0, sys.argv[1])
from blackhole_agent import acceptance_sweep
original = acceptance_sweep.run_probe
def stop_before_last(probe, **options):
    if probe.stem == 'test_standard':
        os._exit(47)
    return original(probe, **options)
acceptance_sweep.run_probe = stop_before_last
runpy.run_path(sys.argv[2], run_name='__main__')
"""


def observe(scratch):
    from blackhole_agent import acceptance_sweep, loop_acceptance_hygiene as hygiene
    from blackhole_agent.durable_state import durable_read_path
    from blackhole_agent.loop_acceptance_hygiene import HYGIENE_TASK_NAME, dispatch_acceptance_hygiene, schedule_acceptance_hygiene

    source = Path(hygiene.__file__).resolve().parents[1]
    helpers = source.parent / "tests" / "acceptance" / "test_promotion_locked_dependencies.py"
    fixture = run_path(str(helpers))["PromotionFixture"](scratch, checkout="shop checkout")
    repo, output = fixture.repo, scratch / "nightly jobs & reports"
    git, commit = fixture.git, fixture.commit
    probes = repo / "tests" / "acceptance"
    probes.mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "src/invoice.py").write_text(APPLICATION, encoding="utf-8")
    rates = repo / "rates"
    rates.mkdir()
    regions = ("standard", "reduced", "local", "crashing", "crashing_gap", "draft", "relapse")
    for region in regions:
        (rates / region).write_text("8")
        (probes / f"test_{region}.py").write_text(ORDER.format(region=region), encoding="utf-8")
    commit("open shop")
    scheduler = Mock(return_value={"backend": "fixture", "applied": True})
    scheduled = schedule_acceptance_hygiene(repo, output, scheduler=scheduler)
    interrupt = [sys.executable, "-I", "-c", INTERRUPT, str(source), scheduled["launcher_path"]]
    order_log = Path(os.environ["BLACKHOLE_TEST_ORDER_LOG"])

    def abort_sweep():
        order_log.write_text("", encoding="ascii")
        return subprocess.run(interrupt, cwd=scratch, capture_output=True, timeout=30).returncode

    aborted = abort_sweep()
    report_file = durable_read_path(hygiene.hygiene_report_path(repo, output))
    unpublished = not report_file.exists()
    first = dispatch_acceptance_hygiene(repo, output)
    same_release_orders = order_log.read_text(encoding="ascii").splitlines()
    previous_report = report_file.read_bytes()
    after_completion = abort_sweep()
    old_report_preserved = report_file.read_bytes() == previous_report
    fresh_orders = order_log.read_text(encoding="ascii").splitlines()
    order_log.write_text("", encoding="ascii")
    (repo / "edition").write_text("0")
    releases = [commit("publish the shop catalog")]
    on_release = dispatch_acceptance_hygiene(repo, output)
    new_release_orders = order_log.read_text(encoding="ascii").splitlines()
    initial_orders = [f"{region} 1350" for region in sorted(regions)]
    abort_sweep()
    original = acceptance_sweep.run_probe

    def edit_after_last_probe(probe, **options):
        result = original(probe, **options)
        if probe.stem == "test_standard":
            (rates / "local").write_text("12")
        return result

    with patch.object(acceptance_sweep, "run_probe", edit_after_last_probe):
        changed = dispatch_acceptance_hygiene(repo, output)
    (rates / "local").write_text("8")
    live_edit = next(row["observed"] for row in changed["probes"] if Path(row["path"]).stem == "test_local")
    changes = {
        2: {"crashing": "release feed error", "relapse": "20"},
        3: {"crashing": "8", "reduced": "temporarily unavailable", "crashing_gap": "temporary feed error"},
        4: {"standard": "20", "crashing": "release feed error"},
        5: {"reduced": "20", "crashing_gap": "release feed error", "relapse": "8"},
        6: {"relapse": "20"},
    }
    for edition in range(1, 9):
        (repo / "edition").write_text(str(edition))
        if edition == 4:
            git("switch", "-qc", "change-standard-rate")
        for region, rate in changes.get(edition, {}).items():
            (rates / region).write_text(rate)
        if edition == 4:
            commit("change rate on topic branch")
            git("switch", "-q", "-")
            git("merge", "--no-ff", "-qm", "publish changed rate", "change-standard-rate")
            releases.append(git("rev-parse", "HEAD"))
        else:
            releases.append(commit(f"publish catalog {edition}"))
    (rates / "local").write_text("12")
    git("add", "rates/local")
    (rates / "local").write_text("24")
    (rates / "draft").write_text("draft feed error")
    (repo / "draft.txt").write_text("operator's next catalog")
    before = fixture.state()
    task = ElementTree.parse(scheduled["task_xml_path"])
    executable = task.findtext(".//{*}Exec/{*}Command")
    arguments = task.findtext(".//{*}Exec/{*}Arguments")
    command = subprocess.list2cmdline([executable]) + " " + arguments if os.name == "nt" else scheduled["command"]
    order_log.write_text("", encoding="ascii")
    launched = subprocess.run(command, cwd=scratch, capture_output=True, timeout=60)
    orders = [line.split() for line in order_log.read_text(encoding="ascii").splitlines()]
    standard_orders, relapse_orders = ([cents for region, cents in orders if region == name]
                                       for name in ("standard", "relapse"))
    report = json.loads(durable_read_path(Path(first["report_path"])).read_text(encoding="utf-8"))
    origins = {row["name"]: row.get("history", {}) for row in report["regressions"]}
    totals = {Path(p["path"]).stem: p["observed"]["cents"] for p in report["probes"] if p["observed"]}
    exact, gap, dirty = (origins.get("test_" + name, {}) for name in ("standard", "reduced", "local"))
    crash, crash_gap, crash_draft = (origins.get("test_" + name, {}) for name in ("crashing", "crashing_gap", "draft"))
    samples, relapse = exact.get("samples", {}), origins.get("test_relapse", {})
    checks = {
        "schedules_recurring_sweep": scheduled["scheduled"] and not scheduled["ran"] and scheduler.call_count == 1
        and scheduler.call_args.args[0]["name"] == HYGIENE_TASK_NAME,
        "green_pass_clean": first["ok"] and not first["regressions"],
        "interrupted_sweep_resumes": aborted == 47 and unpublished and first["sweep"]["met"] == len(regions)
        and same_release_orders == initial_orders,
        "completed_sweep_expires": after_completion == 47 and old_report_preserved and fresh_orders == initial_orders[:-1],
        "new_release_rechecks_all": on_release["ok"] and on_release["sweep"]["met"] == len(regions)
        and new_release_orders == initial_orders,
        "edit_during_resume_refreshes_report": live_edit == {"cents": 1400} and not changed["ok"],
        "registered_command": arguments == subprocess.list2cmdline(scheduled["command"][1:]) and launched.returncode == 1,
        "regression_surfaces_automatically": not report["ok"] and all(row["previously_green"] for row in report["regressions"]),
        "durable_report_names_regression": set(origins) == {f"test_{name}" for name in regions},
        "live_invoices": totals == {"test_standard": 1500, "test_reduced": 1500, "test_local": 1550, "test_relapse": 1500},
        "exact_release": exact.get("first_bad") == releases[4] and exact.get("last_good") == releases[3],
        "replayed_totals": [samples.get(releases[i], {}).get("observed") for i in (3, 4)] == [
            {"cents": 1350}, {"cents": 1500}],
        "standard_replay_bound": standard_orders[:1] == ["1500"] and len(standard_orders) == 1 + len(samples)
        and 0 < len(samples) <= 5,
        "relapse_release": relapse.get("first_bad") == releases[6] and relapse.get("last_good") == releases[5],
        "identical_relapse_releases_share_a_replay": relapse_orders == ["1500", "1500", "1350", "1350"]
        and relapse.get("first_bad_replayed_at") == releases[-1],
        "untestable_interval": gap.get("candidates") == releases[3:6] and gap.get("first_bad") is None
        and all(gap.get("samples", {}).get(sha, {}).get("error") for sha in releases[3:5]),
        "checkout_only": dirty.get("status") == "bad_endpoint_passed" and dirty.get("first_bad") is None
        and dirty.get("samples", {}).get(releases[-1], {}).get("observed") == {"cents": 1350},
        "crash_release": crash.get("first_bad") == releases[4] and crash.get("last_good") == releases[3]
        and crash.get("samples", {}).get(releases[4], {}).get("exit_code") == 1
        and "release feed error" in crash.get("samples", {}).get(releases[4], {}).get("diagnostic", ""),
        "other_crash_bounds_release": crash_gap.get("candidates") == releases[3:6] and crash_gap.get("first_bad") is None
        and "temporary feed error" in crash_gap.get("samples", {}).get(releases[3], {}).get("error", ""),
        "draft_crash_unattributed": crash_draft.get("status") == "bad_endpoint_passed" and crash_draft.get("first_bad") is None,
        "operator_edits_preserved": fixture.state() == before and (repo / "draft.txt").read_text() == "operator's next catalog",
    }
    for path in rates.iterdir():
        path.write_text("8")
    recovered = dispatch_acceptance_hygiene(repo, Path(scheduled["hygiene_dir"]))
    checks["recovery_clears_regression"] = recovered["ran"] and recovered["ok"] and not recovered["regressions"]
    last_green = commit("restore invoice totals")
    green = dispatch_acceptance_hygiene(repo, output)
    removed = probes / "test_local.py"
    script = removed.read_bytes()
    removed.unlink()
    commit("publish without local invoice check")
    lost = subprocess.run(command, cwd=scratch, capture_output=True, timeout=60)
    missing = json.loads(durable_read_path(Path(green["report_path"])).read_bytes())
    finding = next((row for row in missing["regressions"] if row["name"] == removed.stem), {})
    checks["missing_green_check_fails_scheduled_run"] = (
        green["ok"] and lost.returncode == 1 and not missing["ok"] and missing["sweep"]["met"] == len(regions) - 1
        and finding.get("verdict") == "missing" and finding.get("last_green_commit") == last_green
    )
    checks["missing_check_survives_next_dispatch"] = dispatch_acceptance_hygiene(repo, output)["regressions"] == [finding] and bool(finding)
    removed.write_bytes(script)
    commit("restore local invoice check")
    restored = dispatch_acceptance_hygiene(repo, output)
    checks["restored_check_clears_finding"] = restored["ok"] and restored["sweep"]["met"] == len(regions) and not restored["regressions"]

    def advance_during_sweep(count):
        editions = iter(range(count))
        published = []

        def advance(probe, **options):
            row = original(probe, **options)
            if (edition := next(editions, None)) is not None:
                for region in ("crashing", "standard"):
                    (rates / region).write_text(str(12 + edition * 4))
                published.append(commit(f"publish invoice rates {edition}"))
            return row

        with patch.object(acceptance_sweep, "run_probe", advance):
            return dispatch_acceptance_hygiene(repo, output), published

    def release_observations(sweep):
        return {Path(row["path"]).stem: row["observed"]["cents"] for row in sweep.get("probes", [])}

    caught_up, published = advance_during_sweep(2)
    caught_up_totals = release_observations(caught_up)
    culprits = {row["name"]: row.get("history", {}).get("first_bad") for row in caught_up.get("regressions", [])}
    changed_regions = {"test_crashing", "test_standard"}
    checks["release_advance_keeps_one_revision"] = (
        len(published) == 2 and caught_up.get("checkout_commit") == published[-1]
        and {name: caught_up_totals.get(name) for name in changed_regions} == dict.fromkeys(changed_regions, 1450)
        and culprits == dict.fromkeys(changed_regions, published[0])
    )
    state_file = durable_read_path(Path(restored["state_path"]))
    last_records = report_file.read_bytes(), state_file.read_bytes()
    churn, _ = advance_during_sweep(7)
    preserved = last_records == (report_file.read_bytes(), state_file.read_bytes())
    current = dispatch_acceptance_hygiene(repo, output)
    current_totals = release_observations(current)
    expected = 1250 + 1250 * int((rates / "standard").read_text()) // 100
    checks["churn_preserves_report_until_stable"] = (
        churn.get("retryable") is True and not churn["ok"] and preserved
        and current.get("checkout_commit") == git("rev-parse", "HEAD")
        and {current_totals.get(name) for name in changed_regions} == {expected}
    )
    observed = {"totals": totals, "checks": checks, "possible_commits": gap.get("candidates", []),
                "expected_relapse": releases[6], "reported_relapse": relapse.get("first_bad"),
                "relapse_orders": relapse_orders, "missing_check": finding,
                "after_interrupt": same_release_orders, "fresh_interrupted_sweep": fresh_orders,
                "on_new_release": new_release_orders, "live_edit": live_edit,
                "release_advance": {"totals": caught_up_totals, "culprits": culprits, "published": published},
                "continuous_churn": {"retryable": churn.get("retryable"), "preserved": preserved, "settled": current_totals}}
    return {"passed": all(checks.values()), "observed": observed}


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="invoice-history-") as tmp:
            with patch.dict(os.environ, BLACKHOLE_TEST_ORDER_LOG=str(Path(tmp) / "observed orders")):
                result = observe(Path(tmp))
    except Exception as exc:
        result = {"passed": False, "observed": {"error": str(exc)}}
    print(json.dumps(result))
