"""Private pytest worker and hook plugin for shard and validation replay."""

import atexit
import hashlib
import importlib.util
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
    names = json.loads((directory.parent / "test-files.json").read_bytes())
    paths = {os.path.normcase(os.path.abspath(name)): name for name in names}
    basenames = {os.path.basename(path) for path in paths}
    loaded = set()
    opaque = False
    pid = os.getpid()

    def remember(filename):
        nonlocal opaque
        name = os.path.normcase(os.path.basename(filename)) if isinstance(filename, str) else ""
        if name in basenames:
            try:
                source = paths.get(os.path.normcase(os.path.abspath(filename)))
                if source is not None:
                    loaded.add(source)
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

    def pytest_sessionstart(session):
        # Start with the project's normal rootdir and config even for a one-file shard.
        targets = json.loads((_shard_dir / "targets.json").read_bytes())
        args = session.config.args
        session.config.args = targets
        if not any("::" in arg for arg in args):
            return
        selected = defaultdict(list)
        roots = []
        for arg in args:
            name, separator, _ = arg.partition("::")
            path = Path(name).resolve()
            if session.config.option.pyargs and not path.exists():
                spec = importlib.util.find_spec(name)
                if spec and spec.origin:
                    path = Path(spec.origin).resolve()
                    if spec.submodule_search_locations is not None:
                        path = path.parent
            if separator:
                if not path.is_file():
                    raise pytest.UsageError(f"sharding a named case requires a project file: {arg}")
                selected[path].append(arg)
            else:
                roots.append(path)
        session.config.args = []
        for target in targets:
            path = Path(target).resolve()
            if path in selected and not any(path.is_relative_to(root) for root in roots):
                session.config.args.extend(selected[path])
            else:
                session.config.args.append(target)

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
    limit = collection_limit = 0
    if __name__ == "_blackhole_pytest_cases":
        limit = float(os.environ.get("_BLACKHOLE_CASE_DEADLINE") or 0)
        collection_limit = float(os.environ.get("_BLACKHOLE_COLLECTION_DEADLINE") or 0)
    else:
        # A pytest subprocess launched by a test is a separate invocation.
        plugins = os.environ.get("PYTEST_PLUGINS", "").split(",")
        os.environ["PYTEST_PLUGINS"] = ",".join(plugin for plugin in plugins if plugin != __name__)
    _register_phases(config, Path(__file__).resolve().parent, limit, collection_limit)


def _register_phases(config, directory, limit=0, collection_limit=0):
    parallel = config.getoption("numprocesses", default=0) or config.getoption("dist", default="no") != "no"
    if parallel or hasattr(config, "workerinput"):
        if limit or collection_limit:
            raise pytest.UsageError("Blackhole deadlines require serial pytest execution")
        return
    if __name__ == "_blackhole_pytest_cases":
        atexit.register(_save_test_imports)
    config.pluginmanager.register(_Cases(config, directory, limit, collection_limit))


class _Cases:
    def __init__(self, config, directory, limit, collection_limit):
        self.directory = directory
        recovery = directory / "recovery.json"
        prior = json.loads(recovery.read_bytes()) if recovery.exists() else {}
        self.entered = set(prior.get("entered", ()))
        self.omitted = set(prior.get("omitted", ()))
        self.maxfail = config.option.maxfail
        if self.maxfail:
            config.option.maxfail -= prior.get("failures", 0)
        self.events = (directory / "events").open("a", encoding="ascii", buffering=1)
        self.positions = defaultdict(deque)
        self.current = None
        self.limit = limit
        self.collection_limit = collection_limit
        self.collection_root = config.invocation_params.dir if __name__ == "_blackhole_pytest_cases" else None
        self.deadline = 0.0

    def pytest_unconfigure(self):
        self.events.close()

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_make_collect_report(self, collector):
        root = self.collection_root
        if (root is None or self.current is not None
                or not isinstance(collector, (pytest.File, pytest.Class)) or not collector.path.is_relative_to(root)):
            yield
            return
        self.current = collector.path.relative_to(root).as_posix()
        started = time.monotonic()
        self.deadline = started + self.collection_limit if self.collection_limit else 0
        self.record("collection", (started, self.maxfail, collector.nodeid.partition("::")[0]))
        yield
        self.next_phase("finished")
        self.current = None

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(self, config, items):
        yield  # Observe the final selection, including -k, marks and parametrization.
        collection = self.directory / "collection.json"
        names = [item.nodeid for item in items]
        if collection.exists():
            original = json.loads(collection.read_bytes())["nodeids"]
            indices = [i for i, node in enumerate(original) if node.partition("::")[0] not in self.omitted]
            if names != [original[i] for i in indices]:
                raise pytest.UsageError("pytest collection changed during shard recovery")
        else:
            collection.write_text(json.dumps({"nodeids": names, "maxfail": self.maxfail}), encoding="ascii")
            indices = range(len(items))
        selected, deselected = [], []
        for i, item in zip(indices, items):
            if i in self.entered:
                deselected.append(item)
            else:
                self.positions[item].append(i)
                selected.append(item)
        if deselected:
            config.hook.pytest_deselected(items=deselected)
            items[:] = selected

    def record(self, event, value):
        print(json.dumps([self.current, event, value]), file=self.events)

    def next_phase(self, phase):
        now = time.monotonic()
        if self.deadline and now >= self.deadline:
            # The old phase overran between parent polls. Stop before entering another phase.
            self.record("expired", None)
            os._exit(124)
        self.record(phase, now)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        self.current = self.positions[item].popleft()
        started = time.monotonic()
        self.deadline = started + self.limit if self.limit else 0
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
