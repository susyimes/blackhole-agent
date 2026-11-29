"""Private pytest worker for an archived promotion. Started with python -I -S."""

import hashlib
import json
import sys
from pathlib import Path


class RecordedCases:
    def __init__(self, rows):
        self.rows = [row for row in rows if "::" in row]
        self.modules = dict.fromkeys(row for row in rows if "::" not in row)
        self.selected = {}
        self.outcomes = {}
        self.finished = set()
        self.collection_errors = {}
        self.module_failures = {}

    def pytest_collectreport(self, report):
        if report.nodeid in self.modules:
            self.modules[report.nodeid] = report.outcome
        if report.failed:
            tree = Path.cwd()
            detail = str(report.longrepr)
            for spelling in (str(tree), tree.as_posix(), str(tree).replace("\\", "\\\\")):
                detail = detail.replace(spelling, "<checkout>")
            self.collection_errors[report.nodeid] = detail[-1000:]
            module = report.nodeid.partition("::")[0]
            if module in self.modules:
                failures = self.module_failures.setdefault(module, {})
                failures[report.nodeid] = hashlib.sha256(detail.encode("utf-8")).hexdigest()

    def pytest_collection_finish(self, session):
        if not self.rows:  # Pytest's collect-only mode already suppresses all test bodies.
            return
        # A summary can include " - <exception>", and that delimiter can also
        # occur inside a parameter ID. Match against the real collected IDs.
        items = session.items
        for row in self.rows:
            matches = [item.nodeid for item in items if row == item.nodeid or row.startswith(item.nodeid + " - ")]
            if row in matches:
                self.selected[row] = row
            elif len(matches) == 1:
                self.selected[row] = matches[0]
        wanted = set(self.selected.values())
        session.config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in wanted])
        items[:] = [item for item in items if item.nodeid in wanted]

    def pytest_runtest_logreport(self, report):
        if report.when != "call" and report.passed:
            return
        outcome = {"nodeid": report.nodeid, "status": report.outcome}
        if hasattr(report, "wasxfail"):
            outcome["status"] = "xfail"
        elif report.failed and report.when == "call":
            crash = getattr(report.longrepr, "reprcrash", None)
            if crash is None:
                outcome["status"] = "error"
            else:
                tree = Path.cwd()
                message = crash.message.replace(str(tree), "<checkout>")
                path = Path(crash.path)
                origin = (path.relative_to(tree) if path.is_relative_to(tree) else path).as_posix()
                diagnostic = json.dumps([origin, crash.lineno, message]).encode("utf-8")
                outcome.update(file=origin, line=crash.lineno, message=message[:800],
                               failure=hashlib.sha256(diagnostic).hexdigest())
        elif report.failed:
            outcome.update(status="error", phase=report.when)
        self.outcomes[report.nodeid] = outcome

    def pytest_runtest_logfinish(self, nodeid):
        self.finished.add(nodeid)

    def results(self):
        cases = {row: self.outcomes[node] for row, node in self.selected.items()
                 if node in self.finished and node in self.outcomes}
        for module, status in self.modules.items():
            if status is None and module not in self.module_failures:
                continue
            observation = {"phase": "collection", "nodeid": module, "status": status}
            # The module collector can succeed before a class inside it fails collection.
            if failures := self.module_failures.get(module):
                diagnostic = json.dumps(failures, sort_keys=True).encode("utf-8")
                observation.update(status="failed", failure=hashlib.sha256(diagnostic).hexdigest(),
                                   message=self.collection_errors[min(failures)])
            cases[module] = observation
        report = {"cases": cases}
        if self.collection_errors:
            report["collection_errors"] = self.collection_errors
        return report


def main():
    selection = Path(sys.argv[1])
    request = json.loads(selection.read_bytes())
    # On Python 3.10–3.13, -S also hides the virtual environment's prefixes.
    sys.prefix, sys.exec_prefix = request["prefix"], request["exec_prefix"]
    sys.path.extend(request["libraries"])
    import pytest

    tree = Path.cwd()
    sys.path[:0] = [str(tree / "src"), str(tree)]
    cases = RecordedCases(request["rows"])
    mode = [] if cases.rows else ["--collect-only"]
    code = pytest.main(["--rootdir", str(tree), "--color=no", "-q", "--tb=line", "-p", "no:cacheprovider",
                        "--continue-on-collection-errors", *mode, "-o", "addopts=", "--", *request["files"]],
                       plugins=[cases])
    selection.with_name("results.json").write_text(json.dumps(cases.results()), encoding="ascii")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
