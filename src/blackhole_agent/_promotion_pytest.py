"""Private pytest worker for an archived promotion. Started with python -I -S."""

import hashlib
import json
import sys
from pathlib import Path


class RecordedCases:
    def __init__(self, rows):
        self.rows = rows
        self.selected = {}
        self.outcomes = {}
        self.finished = set()
        self.collection_errors = {}

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_errors[report.nodeid] = str(report.longrepr)[-1000:]

    def pytest_collection_finish(self, session):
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
    code = pytest.main(["--rootdir", str(tree), "--color=no", "-q", "--tb=line", "-p", "no:cacheprovider",
                        "--continue-on-collection-errors", "-o", "addopts=", "--", *request["files"]], plugins=[cases])
    results = {row: cases.outcomes[node] for row, node in cases.selected.items()
               if node in cases.finished and node in cases.outcomes}
    report = {"cases": results}
    if cases.collection_errors:
        report["collection_errors"] = cases.collection_errors
    selection.with_name("results.json").write_text(json.dumps(report), encoding="ascii")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
