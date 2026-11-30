"""Private isolated pytest worker for an archived promotion."""

import hashlib
import json
import sys
from pathlib import Path


def _normalize(detail, tree):
    for spelling in (str(tree), tree.as_posix(), str(tree).replace("\\", "\\\\")):
        detail = detail.replace(spelling, "<checkout>")
    return detail


def _fingerprint(detail):
    return hashlib.sha256(detail.encode("utf-8")).hexdigest()


class RecordedCases:
    def __init__(self, rows, contextual):
        self.rows = [row for row in rows if "::" in row]
        self.modules = dict.fromkeys(row for row in rows if "::" not in row)
        self.selected = {}
        self.wanted = set()
        self.contextual = contextual
        self.outcomes = {}
        self.finished = set()
        self.collection_errors = {}

    def pytest_collectreport(self, report):
        if report.nodeid in self.modules:
            self.modules[report.nodeid] = report.outcome
        if report.failed:
            detail = _normalize(str(report.longrepr), Path.cwd())
            self.collection_errors[report.nodeid] = (_fingerprint(detail), detail[-1000:])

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
        self.wanted = set(self.selected.values())
        if not self.contextual:
            session.config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in self.wanted])
            items[:] = [item for item in items if item.nodeid in self.wanted]

    def pytest_runtest_logreport(self, report):
        if report.nodeid not in self.wanted:
            return
        outcome = {"status": report.outcome}
        if hasattr(report, "wasxfail"):
            outcome["status"] = "xfail"
        elif report.failed:
            crash = getattr(report.longrepr, "reprcrash", None)
            if crash is None and report.when == "call":
                outcome["status"] = "error"
            elif crash is None:
                message = _normalize(str(report.longrepr), Path.cwd())
                outcome.update(message=message[-800:], failure=_fingerprint(message))
            else:
                tree = Path.cwd()
                message = _normalize(crash.message, tree)
                path = Path(crash.path)
                origin = (path.relative_to(tree) if path.is_relative_to(tree) else path).as_posix()
                diagnostic = json.dumps([origin, crash.lineno, message])
                outcome.update(file=origin, line=crash.lineno, message=message[:800],
                               failure=_fingerprint(diagnostic))
        self.outcomes.setdefault(report.nodeid, {})[report.when] = outcome

    def pytest_runtest_logfinish(self, nodeid):
        if nodeid in self.wanted:
            self.finished.add(nodeid)

    def results(self):
        cases = {row: (node, self.outcomes[node]) for row, node in self.selected.items()
                 if node in self.finished and node in self.outcomes}
        for module, status in self.modules.items():
            # The module collector can succeed before a class inside it fails collection.
            failures = {node: digest for node, (digest, _) in self.collection_errors.items()
                        if node.partition("::")[0] == module}
            observation = {"status": status}
            if failures:
                observation.update(status="failed", failure=_fingerprint(json.dumps(failures, sort_keys=True)),
                                   message=self.collection_errors[min(failures)][1])
            if observation["status"] is not None:
                cases[module] = (module, {"collection": observation})
        errors = {node: detail for node, (_, detail) in self.collection_errors.items()}
        return {"cases": cases, **({"collection_errors": errors} if errors else {})}


def main():
    request = json.load(sys.stdin)
    if "libraries" in request:
        # On Python 3.10–3.13, -S also hides the legacy environment's prefixes.
        sys.prefix, sys.exec_prefix = request["prefix"], request["exec_prefix"]
        sys.path.extend(request["libraries"])
    import pytest

    tree = Path.cwd()
    sys.path[:0] = [str(tree / "src"), str(tree)]
    cases = RecordedCases(request["rows"], request["contextual"])
    args = ["-q"]
    if not cases.contextual:
        args += ["--rootdir", str(tree), "--color=no", "--tb=line", "-p", "no:cacheprovider",
                 "--continue-on-collection-errors", "-o", "addopts="]
        if not cases.rows:
            args.append("--collect-only")
    code = pytest.main([*args, "--", *request["files"]], plugins=[cases])
    Path(sys.argv[1]).write_text(json.dumps(cases.results()), encoding="ascii")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
