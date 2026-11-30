"""Fetch disjoint bytes of a persisted artifact through the public HTTP service."""

import http.client
import json
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path

from blackhole_agent.invocation_artifacts import prepare_artifact_dir

TOKEN = "sparse-artifact-fixture"
URL = "/artifacts/persisted/output.bin"


@contextmanager
def serving(root):
    with subprocess.Popen(
        [sys.executable, "-m", "blackhole_agent.capability_service", "serve",
         "--port", "0", "--root", str(root), "--token", TOKEN],
        stdout=subprocess.PIPE, text=True,
    ) as server:
        try:
            yield json.loads(server.stdout.readline())["listening"]
        finally:
            server.kill()
            server.wait(timeout=10)


def download(port, **headers):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        client.request("GET", URL, headers={"Authorization": f"Bearer {TOKEN}", **headers})
        reply = client.getresponse()
        return reply.status, reply.headers, reply.read()
    finally:
        client.close()


def observe(root):
    data = bytes(range(251)) * 50_000 + b"original"
    target = prepare_artifact_dir(root, "persisted") / "output.bin"
    target.write_bytes(data)
    with serving(root) as port:
        initial, first, prefix = download(port, Range="bytes=0-30")
    tag = first["ETag"]
    size = len(data)
    spans = [(4_194_300, 4_194_320), (size - 8, size - 1), (13, 23)]
    request = {"Range": f"bytes=4194300-4194320,-8,{size + 9}-,13-23", "If-Range": tag}
    with serving(root) as port:
        status, headers, body = download(port, **request)
        resumed, _, tail = download(port, Range="bytes=31-", **{"If-Range": tag})
        cached, _, cached_body = download(port, **request, **{"If-None-Match": tag})
        redundant, _, redundant_body = download(port, Range="bytes=0-,0-")
        replacement = data[:-8] + b"replaced"
        target.write_bytes(replacement)
        stale, changed, whole = download(port, **request)

    content_type = headers.get("Content-Type", "")
    message = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    parts = [(part["Content-Range"], part.get_content_type(), part.get_payload(decode=True))
             for part in message.iter_parts()]
    expected = [(f"bytes {start}-{end}/{size}", "application/octet-stream", data[start:end + 1])
                for start, end in spans]
    observed = dict(
        multipart_status=status, artifact_bytes=size, response_bytes=len(body), parts=len(parts),
        matching_parts=parts == expected, exact_length=headers.get("Content-Length") == str(len(body)),
        multipart_etag=headers.get("ETag") == tag and bool(tag),
        single_range_reconstructed=initial == resumed == 206 and prefix + tail == data,
        cached_status=cached, redundant_status=redundant,
        stale_status=stale, stale_replacement=whole == replacement and changed.get("ETag") not in (None, tag),
    )
    return (
        status == 206 and message.get_content_type() == "multipart/byteranges" and not message.defects
        and headers.get("Content-Range") is None and len(body) < 1024
        and all(observed[key] for key in ("matching_parts", "exact_length", "multipart_etag",
                                         "single_range_reconstructed", "stale_replacement"))
        and cached == 304 and not cached_body and redundant == 200 and redundant_body == data and stale == 200
    ), observed


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory() as folder:
            passed, observed = observe(Path(folder))
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        passed, observed = False, {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps({"passed": passed, "observed": observed}))
