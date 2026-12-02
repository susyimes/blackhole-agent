"""Exercise the registry download, staging, and invocation of a wheel-only release."""

import base64
import hashlib
import io
import json
import sys
import sysconfig
import tarfile
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blackhole_agent import capability_foraging as forage
from blackhole_agent.capability_forage_targets import forage_request_for
from blackhole_agent.capability_service import InvocationError, invoke_capability


def observe(root):
    request = {"registry": "pypi", "name": "invoice-quote", "slug": "invoice-quote", "version": "1.0"}
    host = "https://files.example/"
    wheel = "invoice_quote-1.0-py2.py3-none-any.whl"
    platform = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    impl = f"cp{sys.version_info.major}{sys.version_info.minor}"
    other_abi = impl if sysconfig.get_config_var("Py_GIL_DISABLED") else impl + "t"
    incompatible = f"invoice_quote-1.0-{impl}-{other_abi}-{platform}.whl"
    source = "invoice_quote-1.0.tar.gz"
    module = b"def quote(text: str) -> str:\n    return 'Invoice: ' + text.upper()\n"
    dist_info = "invoice_quote-1.0.dist-info"
    wheel_bytes, source_bytes = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(wheel_bytes, "w") as archive:
        files = {
            "invoice_quote-1.0.data/purelib/invoice_quote/__init__.py": module,
            f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: py2-none-any\nTag: py3-none-any\n",
            f"{dist_info}/METADATA": b"Metadata-Version: 2.1\nName: invoice-quote\nVersion: 1.0\n",
        }
        record = []
        for path, data in files.items():
            archive.writestr(path, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            record.append(f"{path},sha256={digest},{len(data)}\n")
        archive.writestr(f"{dist_info}/RECORD", "".join(record) + f"{dist_info}/RECORD,,\n")
    with tarfile.open(fileobj=source_bytes, mode="w:gz") as archive:
        info = tarfile.TarInfo("invoice_quote-1.0/invoice_quote/__init__.py")
        info.size = len(module)
        archive.addfile(info, io.BytesIO(module))
    payloads = {host + wheel: wheel_bytes.getvalue(), host + source: source_bytes.getvalue()}
    digest = hashlib.sha256(payloads[host + wheel]).hexdigest()
    release = [{"url": host + name, "filename": name, "packagetype": kind,
                "digests": {"sha256": hashlib.sha256(payloads.get(host + name, b"unused")).hexdigest()}}
               for name, kind in ((incompatible, "bdist_wheel"), (wheel, "bdist_wheel"), (source, "sdist"))]
    registry_url = "https://pypi.org/pypi/invoice-quote/1.0/json"

    def run(name, files, *, catalog=False):
        calls = []
        work = root / name
        work.mkdir()
        (work / "pyproject.toml").write_text("[project]\nname = 'fixture'\nversion = '1.0'\n", encoding="utf-8")
        metadata = json.dumps({"info": {"version": "1.0"}, "urls": files}).encode()

        def registry(url, timeout):
            calls.append(url)
            if url == registry_url:
                return io.BytesIO(metadata)
            if url in payloads:
                return io.BytesIO(payloads[url])
            raise OSError("no binary at this URL")

        with patch.object(forage, "_urlopen", registry):
            entry = forage_request_for(request, repo_root=work, live_fetch=True) if catalog else request
            result = forage.forage_package(entry, repo_root=work, scenario=False)
        with patch.object(forage, "_urlopen", side_effect=OSError("registry offline")) as offline:
            try:
                invoked = invoke_capability(work, "capability.absorbed-invoice-quote", {"text": "late fee 21"})
                output, status = invoked["output"], 200
            except InvocationError as error:
                output, status = None, error.status
            assert not offline.called
        return {"ok": result.get("ok", False), "output": output, "status": status,
                "metadata_reads": calls.count(registry_url),
                "downloads": [url.removeprefix(host) for url in calls if url != registry_url],
                "digest": (result.get("fetch") or entry.get("origin") or {}).get("sha256"),
                "error": result.get("error", "")}

    observed = {name: run(name, release[:2], catalog=name == "catalog") for name in ("direct", "catalog")}
    observed["bad_digest"] = run("bad_digest", [{**release[1], "digests": {"sha256": "0" * 64}}])
    observed["incompatible"] = run("incompatible", release[:1])
    observed["source"] = run("source", release, catalog=True)
    output = {"quote_output": "Invoice: LATE FEE 21"}
    passed = all(row["ok"] and row["output"] == output and row["metadata_reads"] == 1
                 and row["downloads"] == [wheel] and row["digest"] == digest
                 for row in (observed["direct"], observed["catalog"]))
    passed &= not observed["bad_digest"]["ok"] and "sha256 mismatch" in observed["bad_digest"]["error"]
    passed &= not observed["incompatible"]["ok"] and not observed["incompatible"]["downloads"]
    passed &= observed["bad_digest"]["status"] == observed["incompatible"]["status"] == 404
    source_observation = observed["source"]
    passed &= source_observation["ok"] and source_observation["downloads"] == [source]
    passed &= source_observation["output"] == output
    return {"passed": passed, "observed": observed}


def test_pypi_wheel_forage(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        result = observe(Path(directory))
    print(json.dumps(result))
