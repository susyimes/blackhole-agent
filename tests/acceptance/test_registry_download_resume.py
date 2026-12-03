# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Retry public package fetches in fresh processes against a disconnecting HTTP mirror."""

import gzip
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blackhole_agent import capability_foraging as forage


CUT = 37019
WHEEL = "parcel-1.0-py3-none-any.whl"
TARBALL = "parcel-1.0.0.tgz"


def archive(filename, contents):
    buffer = io.BytesIO()
    if filename == WHEEL:
        helper = Path(forage.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
        run_path(str(helper))["write_wheel"](buffer, "parcel", "1.0", {
            "parcel/__init__.py": "", "parcel/sample.bin": contents,
        })
        return buffer.getvalue()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path, data in [("package.json", b'{"name":"@rail/parcel","version":"1.0.0"}'), ("sample.bin", contents)]:
            member = tarfile.TarInfo("package/" + path)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return gzip.compress(buffer.getvalue(), mtime=0)


class Mirror(BaseHTTPRequestHandler):
    def do_GET(self):
        filename = self.path.rsplit("/", 1)[-1]
        data = self.server.archives[filename]
        if self.path.startswith("/metadata/"):
            if self.server.mode == "concurrent":
                self.server.ready.wait()
            url = f"http://127.0.0.1:{self.server.server_port}/{filename}"
            if filename == WHEEL:
                meta = {"info": {"version": "1.0"}, "urls": [{"packagetype": "bdist_wheel", "url": url,
                        "digests": {"sha256": hashlib.sha256(data).hexdigest()}}]}
            else:
                meta = {"name": "@rail/parcel", "version": "1.0.0",
                        "dist": {"tarball": url, "shasum": hashlib.sha1(data).hexdigest()}}
            body = json.dumps(meta).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
        else:
            requested = self.headers.get("Range")
            self.server.ranges.append(requested)
            mode = self.server.mode
            partial = mode in {"suffix", "corrupt", "concurrent"}
            if mode == "cache-only":
                self.send_error(503)
                return
            if partial and (requested != f"bytes={CUT}-" or self.headers.get("If-Range") != '"release-1"'):
                self.send_error(409, "only the missing suffix is available")
                return
            start = CUT if partial else 0
            body = data[start:]
            self.send_response(206 if start else 200)
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            if mode != "stop":
                self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", '"release-1"')
            if mode == "cut":
                body = body[:CUT]
            elif mode == "corrupt":
                body = bytes([body[0] ^ 1]) + body[1:]
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def fetch(filename, base, root):
    open_url = forage._urlopen

    def mirror_metadata(request, timeout):
        if isinstance(request, str) and request.startswith(("https://pypi.org/", "https://registry.npmjs.org/")):
            request = f"{base}/metadata/{filename}"
        return open_url(request, timeout=timeout)

    with patch.object(forage, "_urlopen", mirror_metadata):
        if filename == WHEEL:
            return forage.fetch_pypi_wheel("parcel", "1.0", root, timeout=20)
        return forage.fetch_npm_tarball("@rail/parcel", "1.0.0", root, timeout=20)


def attempt(name, base, cache, stop=False):
    command = [sys.executable, __file__, name, base, str(cache)]
    run = subprocess.run(command + (["stop"] if stop else []), capture_output=True, text=True, timeout=45)
    if stop and run.returncode == 73:
        return "exited"
    run.check_returncode()
    return json.loads(run.stdout)["ok"]


def observe(root):
    samples = random.Random(17).randbytes(98304)
    rows = {}
    with ThreadingHTTPServer(("127.0.0.1", 0), Mirror) as peer:
        peer.archives = {name: archive(name, samples) for name in (WHEEL, TARBALL)}
        base = f"http://127.0.0.1:{peer.server_port}"
        thread = threading.Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        try:
            for label, name, modes in [("wheel", WHEEL, ["cut", "suffix"]), ("npm", TARBALL, ["cut", "suffix"]),
                                       ("corrupt", WHEEL, ["cut", "corrupt", "full"]),
                                       ("concurrent", TARBALL, ["cut", "concurrent"]),
                                       ("client_exit", WHEEL, ["stop", "cache-only"])]:
                cache = root / label
                published = cache / name if name == WHEEL else cache / "npm" / "@rail" / name
                published.parent.mkdir(parents=True)
                previous = archive(name, b"previous release")
                published.write_bytes(previous)
                peer.ranges = []
                attempts = []
                for peer.mode in modes:
                    if peer.mode == "concurrent":
                        peer.ready = threading.Barrier(2, timeout=15)
                        with ThreadPoolExecutor(2) as callers:
                            retries = [callers.submit(attempt, name, base, cache) for _ in range(2)]
                            outcomes = [retry.result() for retry in retries]
                    else:
                        outcomes = [attempt(name, base, cache, stop=peer.mode == "stop")]
                    contents = published.read_bytes()
                    state = {previous: "previous", peer.archives[name]: "verified"}.get(contents, "unexpected")
                    attempts.extend([outcome, state] for outcome in outcomes)
                rows[label] = {"requests": peer.ranges, "attempts": attempts}
        finally:
            peer.shutdown()
            thread.join()
    success = {"requests": [None, f"bytes={CUT}-"], "attempts": [[False, "previous"], [True, "verified"]]}
    recovered = {"requests": [None, f"bytes={CUT}-", None],
                 "attempts": [[False, "previous"], [False, "previous"], [True, "verified"]]}
    concurrent = {**success, "attempts": [*success["attempts"], [True, "verified"]]}
    restart = {"requests": [None], "attempts": [["exited", "previous"], [True, "verified"]]}
    return {"passed": rows == {"wheel": success, "npm": success, "corrupt": recovered,
                               "concurrent": concurrent, "client_exit": restart}, "observed": rows}


if __name__ == "__main__":
    if len(sys.argv) >= 4:
        if sys.argv[4:] == ["stop"]:
            def interrupt_publish(event, args):
                if event == "os.rename" and Path(args[1]) == Path(sys.argv[3]) / WHEEL:
                    os._exit(73)
            sys.addaudithook(interrupt_publish)
        print(json.dumps(fetch(sys.argv[1], sys.argv[2], Path(sys.argv[3]))))
    else:
        with TemporaryDirectory() as directory:
            print(json.dumps(observe(Path(directory))))
