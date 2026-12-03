"""Acquire and execute one Node consumer of three namesakes from a shared offline cache."""

import gzip
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import quote

from blackhole_agent import capability_foraging as forage
from blackhole_agent.capability_forage_targets import live_registry_archive
from blackhole_agent.capability_service import invoke_capability


NAMES = ("@post/parcel-label", "@rail/parcel-label", "parcel-label")
VERSION = "1.2.3"


def tarball(name, version=VERSION):
    stream = io.BytesIO()
    manifest = {"name": name, "version": version, "main": "index.js"}
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for path, data in {
            "package.json": json.dumps(manifest).encode(),
            "index.js": f"exports.label = value => {json.dumps(name + '@' + version)} + '/' + value;".encode(),
        }.items():
            member = tarfile.TarInfo("package/" + path)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return gzip.compress(stream.getvalue(), mtime=0)


def catalog(root, name, version=VERSION):
    hit = live_registry_archive({"registry": "npm", "name": name, "version": version}, repo_root=root)
    return hit["sha256"] if hit else None


def download(root, name, payload):
    leaf = name.rsplit("/", 1)[-1]
    url = f"https://files.example/{name}/-/{leaf}-{VERSION}.tgz"
    meta = {"name": name, "version": VERSION, "dist": {"tarball": url, "shasum": hashlib.sha1(payload).hexdigest()}}
    responses = {f"https://registry.npmjs.org/{quote(name, safe='@')}/{VERSION}": json.dumps(meta).encode(),
                 url: payload}
    with patch.object(forage, "_urlopen", side_effect=lambda url, timeout: io.BytesIO(responses[url])):
        return forage.fetch_npm_tarball(name, VERSION, forage.registry_download_dir(root))["ok"]


def offline_consumer(root):
    source = root / "shipping"
    source.mkdir()
    manifest = {"name": "shipping", "main": "index.mjs", "dependencies": dict.fromkeys(NAMES, VERSION)}
    (source / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    imports = [f"import p{i} from '{name}';" for i, name in enumerate(NAMES)]
    code = "export function shipping(value) { return [p0,p1,p2].map(p => p.label(value)).join('|'); }"
    (source / "index.mjs").write_text("\n".join([*imports, code]), encoding="utf-8")
    with patch.object(forage, "_urlopen", side_effect=OSError("registry offline")) as network:
        digests = [catalog(root, name) for name in NAMES]
        result = forage.forage_package({"source": source, "name": "shipping", "runtime": "node"},
                                       repo_root=root, scenario=False)
        output = None
        if result["ok"]:
            output = invoke_capability(root, result["capability_id"], {"arg0": "box-17"})["output"]
        return {"catalog": digests, "output": output, "network_reads": network.call_count,
                "error": result.get("error", "")}


def observe(root):
    cache = forage.registry_download_dir(root)
    cache.mkdir(parents=True)
    payloads = [tarball(name) for name in NAMES]
    expected = [hashlib.sha256(data).hexdigest() for data in payloads]
    (cache / f"parcel-label-{VERSION}.tgz").write_bytes(payloads[0])
    (cache / "parcel-label-9.0.0.tgz").write_bytes(payloads[0])
    (cache / "parcel-label-3.0.0.tgz").write_bytes(tarball(NAMES[1], "3.0.0"))
    with patch.object(forage, "_urlopen", side_effect=OSError("registry offline")):
        legacy = [catalog(root, name) for name in NAMES] + [catalog(root, NAMES[0], "9.0.0")]
    fetched = [download(root, name, data) for name, data in zip(NAMES, payloads)]
    refresh = [download(root, NAMES[1], data) for data in (payloads[0], tarball(NAMES[1], "2.0.0"))]
    process = subprocess.run([sys.executable, __file__, str(root)], stdout=subprocess.PIPE, text=True,
                             check=True, timeout=60)
    replay = json.loads(process.stdout)
    output = {"shipping_output": "|".join(f"{name}@{VERSION}/box-17" for name in NAMES)}
    passed = (legacy == [expected[0], None, None, None] and all(fetched) and refresh == [False, False]
              and replay["catalog"] == expected and replay["output"] == output and replay["network_reads"] == 0)
    return {"passed": passed, "observed": {"legacy_hits": [bool(item) for item in legacy], "downloads": fetched,
            "mismatched_refresh_accepted": refresh, **replay}}


if __name__ == "__main__":
    if len(sys.argv) == 2:
        print(json.dumps(offline_consumer(Path(sys.argv[1]))))
    else:
        with TemporaryDirectory() as scratch:
            print(json.dumps(observe(Path(scratch))))
