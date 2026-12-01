"""Private pytest worker and hook plugin for shard and validation replay."""

import atexit
import hashlib
import json
import os
import sys
import time
from collections import defaultdict, deque
from contextlib import suppress
from pathlib import Path
from types import ModuleType

if __name__ == "__main__":
    request = json.load(sys.stdin)
    if "libraries" in request:
        # On Python 3.10–3.13, -S also hides the legacy environment's prefixes.
        sys.prefix, sys.exec_prefix = request["prefix"], request["exec_prefix"]
        sys.path.extend(request["libraries"])

import pytest  # noqa: E402


def _observe_test_imports(directory):
    """Record sibling test sources even when a loader removes them from sys.modules."""
    tests = Path.cwd() / "tests"
    loaded = set()
    opaque = False
    pid = os.getpid()

    def remember(filename):
        nonlocal opaque
        name = os.path.normcase(os.path.basename(filename)) if isinstance(filename, str) else ""
        if name.startswith("test_") and name.endswith(".py"):
            try:
                if Path(os.path.abspath(filename)).parent == tests:
                    loaded.add(name)
            except (OSError, ValueError):
                opaque = True

    def observe(event, args):
        nonlocal opaque
        if event == "exec":
            remember(args[0].co_filename)
        elif event == "open":
            remember(os.fsdecode(args[0]) if isinstance(args[0], bytes) else args[0])
        elif event in {"subprocess.Popen", "os.system", "os.fork", "os.forkpty", "os.spawn", "os.posix_spawn",
                       "os.startfile", "_winapi.CreateProcess"}:
            opaque = True  # Child processes can load additional test sources.

    sys.addaudithook(observe)
    for module in sys.modules.copy().values():
        if isinstance(module, ModuleType):
            remember(vars(module).get("__file__"))

    def save():
        if not opaque and os.getpid() == pid:
            (directory / "test-imports.json").write_text(json.dumps(sorted(loaded)), encoding="ascii")

    return save


if __name__ == "_blackhole_pytest_cases":
    # Install before pytest loads the initial conftests. Only a serial worker publishes a receipt.
    _shard_dir = Path(__file__).resolve().parent
    _save_test_imports = _observe_test_imports(_shard_dir)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_cmdline_main(config):
        outcome = yield
        if outcome.excinfo is None and not hasattr(config, "workerinput"):
            with (_shard_dir / "events").open("a", encoding="ascii") as stream:
                print(json.dumps([None, "pytest_exit", int(outcome.get_result())]), file=stream)


def _normalize(detail, tree):
    for spelling in (str(tree), tree.as_posix(), str(tree).replace("\\", "\\\\")):
        detail = detail.replace(spelling, "<checkout>")
    return detail


def _fingerprint(detail):
    return hashlib.sha256(detail.encode("utf-8")).hexdigest()


def _failure_detail(report):
    crash = getattr(report.longrepr, "reprcrash", None)
    tree = Path.cwd()
    if crash is None:
        return _normalize(str(report.longrepr), tree), {}
    path = Path(crash.path)
    origin = path.relative_to(tree) if path.is_relative_to(tree) else path
    return _normalize(crash.message, tree), {"file": origin.as_posix(), "line": crash.lineno}


def pytest_configure(config):
    limit = 0
    if __name__ == "_blackhole_pytest_cases":
        limit = float(os.environ.get("_BLACKHOLE_CASE_DEADLINE") or 0)
    else:
        # A pytest subprocess launched by a test is a separate invocation.
        plugins = os.environ.get("PYTEST_PLUGINS", "").split(",")
        os.environ["PYTEST_PLUGINS"] = ",".join(plugin for plugin in plugins if plugin != __name__)
    _register_phases(config, Path(__file__).resolve().parent, limit)


def _register_phases(config, directory, limit=0):
    parallel = config.getoption("numprocesses", default=0) or config.getoption("dist", default="no") != "no"
    if parallel or hasattr(config, "workerinput"):
        if limit:
            raise pytest.UsageError("Blackhole case deadlines require serial pytest execution")
        return
    if __name__ == "_blackhole_pytest_cases":
        atexit.register(_save_test_imports)
    config.pluginmanager.register(_Cases(directory, limit))


class _Cases:
    def __init__(self, directory, limit):
        self.directory = directory
        self.events = (directory / "events").open("a", encoding="ascii", buffering=1)
        self.positions = defaultdict(deque)
        self.current = None
        self.limit = limit
        self.deadline = 0.0

    def pytest_unconfigure(self):
        self.events.close()

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(self, config, items):
        yield  # Observe the final selection, including -k, marks and parametrization.
        collection = self.directory / "collection.json"
        names = [item.nodeid for item in items]
        if collection.exists():
            if names != json.loads(collection.read_bytes())["nodeids"]:
                raise pytest.UsageError("pytest collection changed during shard recovery")
            recovery = json.loads((self.directory / "recovery.json").read_bytes())
            entered = set(recovery["entered"])
            if config.option.maxfail:
                config.option.maxfail -= recovery["failures"]
        else:
            collection.write_text(json.dumps({"nodeids": names, "maxfail": config.option.maxfail}), encoding="ascii")
            entered = set()
        for i, item in enumerate(items):
            if i not in entered:
                self.positions[item].append(i)
        if entered:
            config.hook.pytest_deselected(items=[item for i, item in enumerate(items) if i in entered])
            items[:] = [item for i, item in enumerate(items) if i not in entered]

    def record(self, event, value):
        print(json.dumps([self.current, event, value]), file=self.events)

    def next_phase(self, phase):
        now = time.monotonic()
        if self.limit and now >= self.deadline:
            # The old phase overran between parent polls. Stop before entering another phase.
            self.record("expired", None)
            os._exit(124)
        self.record(phase, now)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        self.current = self.positions[item].popleft()
        started = time.monotonic()
        self.deadline = started + self.limit
        self.record("setup", started)
        yield
        self.next_phase("finished")
        self.current = None

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_call(self):
        self.next_phase("call")
        yield

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self):
        self.next_phase("teardown")
        yield

    def pytest_runtest_logreport(self, report):
        if self.current is not None:
            self.record("result", (report.when, report.outcome, report.duration))


def _record_failure(report, phase):
    if __name__ == "_blackhole_validation_pytest_report" and report.failed and not hasattr(report, "wasxfail"):
        output = Path(__file__).with_suffix(".jsonl")
        message, _ = _failure_detail(report)
        line = json.dumps(dict(nodeid=report.nodeid, phase=phase, message=message[-800:]))
        with suppress(OSError):
            with output.open("ab") as stream:
                if stream.tell() + len(line) + 1 <= 32 * 1024:
                    stream.write((line + "\n").encode("ascii"))


def pytest_collectreport(report):
    _record_failure(report, "collection")


def pytest_runtest_logreport(report):
    _record_failure(report, report.when)


class RecordedCases:
    def __init__(self, rows, contextual, watchdog_directory, test_order):
        self.contextual = contextual
        self.watchdog_directory = watchdog_directory
        self.discover = contextual and not rows
        self.rows = [row for row in rows if "::" in row]
        self.modules = dict.fromkeys(row for row in rows if "::" not in row)
        self.selected, self.pending, self.cases, self.collection_errors = {}, {}, {}, {}
        self.test_order = test_order
        self.order = []

    def pytest_configure(self, config):
        if self.watchdog_directory is not None:
            _register_phases(config, self.watchdog_directory)

    def pytest_collectreport(self, report):
        if report.nodeid in self.modules:
            self.modules[report.nodeid] = report.outcome
        if report.failed:
            if self.discover and report.nodeid:
                self.modules.setdefault(report.nodeid.partition("::")[0], None)
            detail = _normalize(str(report.longrepr), Path.cwd())
            self.collection_errors[report.nodeid] = (_fingerprint(detail), detail[-1000:])

    def pytest_collection_finish(self, session):
        if not self.rows:
            return
        # A summary can include " - <exception>", and that delimiter can also
        # occur inside a parameter ID. Match against the real collected IDs.
        items = session.items
        for row in self.rows:
            matches = [item.nodeid for item in items if row == item.nodeid or row.startswith(item.nodeid + " - ")]
            node = row if row in matches else matches[0] if len(matches) == 1 else None
            if node is not None:
                self.selected.setdefault(node, []).append(row)
        if not self.contextual or self.test_order:
            keep = set(self.test_order or self.selected)
            session.config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in keep])
            items[:] = [item for item in items if item.nodeid in keep]

    def pytest_runtest_logreport(self, report):
        if not self.discover and report.nodeid not in self.selected:
            return
        outcome = {"status": report.outcome}
        if hasattr(report, "wasxfail"):
            outcome["status"] = "xfail"
        elif report.failed:
            message, location = _failure_detail(report)
            if not location and report.when == "call":
                outcome["status"] = "error"
            else:
                diagnostic = json.dumps([*location.values(), message]) if location else message
                outcome.update(location, message=message[-800:], failure=_fingerprint(diagnostic))
        self.pending.setdefault(report.nodeid, {})[report.when] = outcome

    def pytest_runtest_logfinish(self, nodeid):
        if self.test_order is not None:
            self.order.append(nodeid)
        phases = self.pending.pop(nodeid, {})
        if phases:
            rows = self.selected.get(nodeid, ())
            if self.discover and any(phase["status"] == "failed" for phase in phases.values()):
                rows = (nodeid,)
            self.cases.update(dict.fromkeys(rows, (nodeid, phases)))

    def results(self):
        for module, status in self.modules.items():
            # The module collector can succeed before a class inside it fails collection.
            failures = {node: digest for node, (digest, _) in self.collection_errors.items()
                        if node.partition("::")[0] == module}
            observation = {"status": status}
            if failures:
                observation.update(status="failed", failure=_fingerprint(json.dumps(failures, sort_keys=True)),
                                   message=self.collection_errors[min(failures)][1])
            if observation["status"] is not None:
                self.cases[module] = (module, {"collection": observation})
        errors = {node: detail for node, (_, detail) in self.collection_errors.items()}
        result = {"cases": self.cases, **({"collection_errors": errors} if errors else {})}
        if self.test_order is not None:
            result["test_order"] = self.order
        return result


def main(request):
    tree = Path.cwd()
    sys.path[:0] = [str(tree / "src"), str(tree)]
    if "argv" in request:
        return pytest.main(request["argv"])
    output = Path(sys.argv[1])
    watchdog_directory = output.parent if request.get("watch_timeout") else None
    cases = RecordedCases(request["rows"], request["contextual"], watchdog_directory, request.get("test_order"))
    args = []
    if not cases.contextual:
        args += ["-q", "--rootdir", str(tree), "--color=no", "--tb=line", "-p", "no:cacheprovider",
                 "--continue-on-collection-errors", "-o", "addopts="]
        if not cases.rows:
            args.append("--collect-only")
    code = pytest.main([*args, *request["filters"], "--", *request["targets"]], plugins=[cases])
    output.write_text(json.dumps(cases.results()), encoding="ascii")
    return code


if __name__ == "__main__":
    raise SystemExit(main(request))
