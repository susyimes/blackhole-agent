# replay-input: stewardship/tomli-2.4.1/tomli-2.4.1.tar.gz
"""Install parsers offline and call each installed tool with new input."""

import json
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from blackhole_agent.capability_foraging import STEWARDSHIP_ROOT, forage_package
from blackhole_agent.capability_service import build_server


def observe(base: Path) -> dict:
    workspace = base / "workspace"
    workspace.mkdir()
    sources = base / "sources"
    sources.mkdir()
    (sources / "words.py").write_text(
        "class Index:\n"
        "    def rows(self, text: str) -> list[dict]:\n"
        "        return [{'word': word, 'positions': [i]} for i, word in enumerate(text.split())]\n",
        encoding="utf-8",
    )
    invalid = base / "invalid"
    invalid.mkdir()
    (invalid / "measure.py").write_text(
        "def sample(text: str) -> dict:\n"
        "    return {'samples': [len(text) if text else float('nan')]}\n",
        encoding="utf-8",
    )
    document = '[station]\nname = "雪"\n[[station.trips]]\nstops = [2, 5]\nactive = true\n'
    requests = (
        ("tomli", STEWARDSHIP_ROOT / "tomli-2.4.1" / "tomli-2.4.1.tar.gz", {"s": document}),
        ("words", sources, {"text": "north 雪 north"}),
        ("measure", invalid, {"text": "ordinary"}),
    )
    observed = {}
    with patch("blackhole_agent.capability_foraging._urlopen", side_effect=OSError("offline")) as registry:
        installs = {
            name: forage_package({"name": name, "source": source}, repo_root=workspace, scenario=False)
            for name, source, _ in requests
        }
        observed["registry_reads"] = registry.call_count
    with build_server(workspace, token="parser-fixture") as server:
        headers = {"Authorization": "Bearer parser-fixture", "Content-Type": "application/json"}
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            for name, _, inputs in requests:
                body = json.dumps({"capability_id": f"capability.absorbed-{name}", "input": inputs})
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=20)) as client:
                    client.request("POST", "/invoke", body, headers)
                    with client.getresponse() as response:
                        payload = json.load(response)
                        observed[name] = {"status": response.status, "output": payload.get("output")}
                if observed[name]["status"] != 200:
                    observed[name]["rejected"] = installs[name].get("inference", {}).get("rejected", {})
        finally:
            server.shutdown()
            worker.join()
    expected = {
        "tomli": {"loads_output": {"station": {"name": "雪", "trips": [{"stops": [2, 5], "active": True}]}}},
        "words": {"index_rows_output": [
            {"word": "north", "positions": [0]}, {"word": "雪", "positions": [1]}, {"word": "north", "positions": [2]},
        ]},
    }
    passed = observed["registry_reads"] == 0 and all(
        observed[name] == {"status": 200, "output": value} for name, value in expected.items()
    )
    refusal = observed["measure"]
    passed = passed and refusal["status"] == 404 and "held-out" in refusal.get("rejected", {}).get("sample", "")
    return {"passed": passed, "observed": observed}


def test_structured_parser_acquisition(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
