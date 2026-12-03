"""Ask the worker's pytest to discover files without importing the test modules."""

import json
import os
import sys
from pathlib import Path

import pytest


class FileInventory:
    def __init__(self):
        self.files = set()
        self.configs = set()

    def pytest_plugin_registered(self, plugin):
        filename = getattr(plugin, "__file__", None)
        if filename and Path(filename).name == "conftest.py":
            self.configs.add(os.path.abspath(filename))

    @pytest.hookimpl(tryfirst=True)
    def pytest_configure(self, config):
        # File inventory must not replace the last worker's JUnit report.
        config.option.xmlpath = None

    def pytest_sessionstart(self, session):
        if session.config.inipath:
            self.configs.add(str(session.config.inipath))
        # Named cases are selected inside the shard. Only visit their files here.
        session.config.args = [arg.partition("::")[0] for arg in session.config.args]

    @pytest.hookimpl(tryfirst=True)
    def pytest_make_collect_report(self, collector):
        if isinstance(collector, pytest.File):
            self.files.add(collector.path.relative_to(Path.cwd()).as_posix())
            return pytest.CollectReport(collector.nodeid, "passed", None, [])


if __name__ == "__main__":
    # Match python -m pytest's import path in repositories with local plugins.
    sys.path[0] = os.getcwd()
    inventory = FileInventory()
    manifest = Path(sys.argv[1])
    status = pytest.main(["--collect-only", "-q", "-o", f"cache_dir={manifest.parent / 'cache'}"], plugins=[inventory])
    if status in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED):
        receipt = {"files": sorted(inventory.files), "configs": sorted(inventory.configs)}
        manifest.write_text(json.dumps(receipt), encoding="ascii")
        status = pytest.ExitCode.OK
    raise SystemExit(status)
