import subprocess
from xml.etree import ElementTree

from blackhole_agent.suite_shards import run_suite_shards


def test_discovery_errors_and_ignored_conftest_edits_invalidate_a_passing_suite(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--junitxml=invoice.xml")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("conftest.py\ninvoice.xml\n", encoding="ascii")
    config = tmp_path / "conftest.py"
    config.write_text("import pytest\n@pytest.fixture\ndef price(): return 7\n", encoding="ascii")
    (tmp_path / "test_shop.py").write_text("def test_bill(price): assert price == 7\n", encoding="ascii")
    assert run_suite_shards(tmp_path)["ok"]
    assert run_suite_shards(tmp_path)["shards_resumed"] == 1
    assert ElementTree.parse(tmp_path / "invoice.xml").find(".//testcase").get("name") == "test_bill"
    config.write_text("import pytest\n@pytest.fixture\ndef price(): return 8\n", encoding="ascii")
    failed = run_suite_shards(tmp_path)
    assert not failed["ok"] and failed["shards"][0]["failed_cases"] == [{"nodeid": "test_shop.py::test_bill", "phase": "call"}]
    config.write_text("raise RuntimeError('invalid shop configuration')\n", encoding="ascii")
    refused = run_suite_shards(tmp_path)
    assert not refused["ok"] and not refused["shards"]
    assert "invalid shop configuration" in refused["input_errors"][0]


def test_empty_shard_and_named_case_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_helpers.py").write_text("DEFAULT = 0\n", encoding="ascii")
    cases = tmp_path / "test_shop.py"
    cases.write_text("def test_price(): pass\ndef test_excluded(): assert False\n", encoding="ascii")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_price")
    one = run_suite_shards(tmp_path)
    assert one["ok"] and one["shards_passed"] == one["shards_empty"] == 1
    monkeypatch.setenv("PYTEST_ADDOPTS", "test_shop.py::test_price")
    named = run_suite_shards(tmp_path)
    assert named["ok"] and named["shards_total"] == 1
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k not_a_shop_case")
    none = run_suite_shards(tmp_path)
    assert not none["ok"] and none["shards_empty"] == 2
