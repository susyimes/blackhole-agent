"""Run one installed Node tool whose two importers need incompatible decoder releases."""

import hashlib
import io
import json
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blackhole_agent import capability_foraging as forage
from blackhole_agent.capability_service import InvocationError, invoke_capability


def archive(cache, name, version, source, dependencies=None):
    manifest = {"name": name, "version": version, "main": "index.js", "dependencies": dependencies or {}}
    path = cache / f"{name.rsplit('/', 1)[-1]}-{version}.tgz"
    with tarfile.open(path, "w:gz") as tar:
        for filename, content in (("package.json", json.dumps(manifest)), ("index.js", source)):
            data = content.encode()
            entry = tarfile.TarInfo("package/" + filename)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return path


def observe(root, versions):
    source = root / "reader"
    source.mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({
        "name": "reader", "main": "index.mjs", "dependencies": {"classic": "1.0.0", "@page/current": "1.0.0"},
    }), encoding="utf-8")
    (source / "index.mjs").write_text(
        "import classic from 'classic'; import current from '@page/current';\n"
        "export function render(text) { return classic(text) + ' | ' + current(text); }", encoding="utf-8",
    )
    cache = forage.registry_download_dir(root)
    cache.mkdir(parents=True)
    for name, requirement in (("classic", "^4.4.0"), ("@page/current", "^8.0.0")):
        archive(cache, name, "1.0.0", "module.exports = require('@codec/decoder');", {"@codec/decoder": requirement})
    for version in versions:
        archive(cache, "@codec/decoder", version, f"module.exports = text => '{version}/' + text;")

    request = {"source": source, "name": "reader", "runtime": "node", "bundle": False}
    with patch.object(forage, "_urlopen", side_effect=OSError("registry offline")) as network:
        result = forage.forage_package(request, repo_root=root, scenario=False)
        cache.rename(root / "detached-cache")
        source.rename(root / "detached-source")
        try:
            answer = invoke_capability(root, "capability.absorbed-reader", {"arg0": "page"})
            status, output = 200, answer["output"]
        except InvocationError as error:
            status, output = error.status, None
    return {"installed": result["ok"], "status": status, "output": output, "error": result.get("error", ""),
            "registry_reads": network.call_count}


def run(root):
    good = observe(root / "complete", ["4.9.0", "4.10.0", "4.11.0-rc.1", "8.1.0"])
    missing = observe(root / "incomplete", ["4.11.0-rc.1", "8.1.0"])
    passed = (good["installed"] and good["registry_reads"] == 0
              and good["output"] == {"render_output": "4.10.0/page | 8.1.0/page"}
              and not missing["installed"] and missing["status"] == 404)
    return {"passed": passed, "observed": {"complete_cache": good, "missing_release": missing}}


def test_npm_consumer_ranges(tmp_path):
    result = run(tmp_path)
    assert result["passed"], result["observed"]


def test_range_fetch_and_failed_replacement(tmp_path):
    cache = tmp_path / "downloads"
    project = tmp_path / "project"
    cache.mkdir()
    project.mkdir()
    manifest = project / "package.json"
    manifest.write_text(json.dumps({"dependencies": {"formatter": "~1.2"}}), encoding="utf-8")
    archive(cache, "formatter", "2.0.0", "module.exports = 2;")
    payload = archive(tmp_path, "formatter", "1.2.10", "module.exports = 10;").read_bytes()
    registry = "https://registry.npmjs.org/formatter"
    url = "https://files.example/formatter.tgz"
    release = {"name": "formatter", "version": "1.2.10",
               "dist": {"tarball": url, "shasum": hashlib.sha1(payload).hexdigest()}}
    metadata = {"name": "formatter", "versions": dict.fromkeys(["1.2.9", "1.3.0", "1.2.11-beta.1"], {})}
    metadata["versions"]["1.2.10"] = release
    replies = {registry: json.dumps(metadata).encode(), url: payload}
    with patch.object(forage, "_urlopen", side_effect=lambda location, timeout: io.BytesIO(replies[location])) as peer:
        result = forage.close_runtime_dependencies(project, dest_dir=cache, runtime="node")
        assert result["ok"], result
        assert [call.args[0] for call in peer.call_args_list] == [registry, url]
        installed = project / result["extra_paths"][0] / "index.js"
        assert installed.read_bytes() == b"module.exports = 10;"
        manifest.write_text(json.dumps({"dependencies": {"formatter": "^7"}}), encoding="utf-8")
        rejected = forage.close_runtime_dependencies(project, dest_dir=cache, runtime="node")
        assert not rejected["ok"] and "formatter@^7" in rejected["error"]
        assert installed.read_bytes() == b"module.exports = 10;"
        assert peer.call_count == 3


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(run(Path(directory))))
