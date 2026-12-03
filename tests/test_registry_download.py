import hashlib
import io
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from blackhole_agent.registry_download import download_archive


DATA = b"parcel contents"
PIN = hashlib.sha256(DATA).hexdigest()
RANGE = {"range": "bytes=5-", "if-range": '"old"'}


class Reply(io.BytesIO):
    def __init__(self, data, status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = headers


@pytest.fixture
def cache(tmp_path):
    dest = tmp_path / "parcel.tar.gz"
    dest.write_bytes(b"published")
    requests = []

    def fetch(*responses, pin=PIN):
        replies = iter(responses)

        def open_url(request, timeout):
            requests.append({k.lower(): v for k, v in request.header_items()} if isinstance(request, Request) else {})
            reply = next(replies)
            if isinstance(reply, HTTPError):
                raise reply
            return reply

        return download_archive("https://registry.example/parcel", dest, algorithm="sha256", expected=pin,
                                timeout=2, open_url=open_url)

    return dest, requests, fetch


def cut_transfer(cache, *, pin=PIN, etag='"old"'):
    dest, _, fetch = cache
    with pytest.raises(OSError, match="incomplete archive"):
        fetch(Reply(DATA[:5], **{"Content-Length": str(len(DATA)), "ETag": etag}), pin=pin)
    assert dest.read_bytes() == b"published"


@pytest.mark.parametrize("reject_range", [False, True], ids=["ignored", "416"])
def test_full_response_replaces_prefix(cache, reject_range):
    dest, requests, fetch = cache
    cut_transfer(cache)
    refusal = [HTTPError("http://fixture", 416, "range unavailable", {}, io.BytesIO())] if reject_range else []
    assert fetch(*refusal, Reply(DATA))["sha256"] == PIN
    assert dest.read_bytes() == DATA
    assert requests == ([{}, RANGE, {}] if reject_range else [{}, RANGE])


@pytest.mark.parametrize("span, etag", [("bytes 4-14/15", '"old"'), ("bytes 5-14/15", '"new"'),
                                        ("bytes 5-14/20", '"old"')])
def test_inconsistent_suffix_preserves_archive(cache, span, etag):
    dest, requests, fetch = cache
    cut_transfer(cache)
    with pytest.raises(ValueError, match="saved prefix"):
        fetch(Reply(DATA[5:], 206, **{"Content-Range": span, "ETag": etag}))
    assert dest.read_bytes() == b"published"
    assert fetch(Reply(DATA))["sha256"] == PIN
    assert requests == [{}, RANGE, {}]


def test_weak_etag_uses_registry_digest(cache):
    dest, requests, fetch = cache
    cut_transfer(cache, etag='W/"old"')
    assert fetch(Reply(DATA[5:], 206, **{"Content-Range": "bytes 5-14/15"}))["sha256"] == PIN
    assert dest.read_bytes() == DATA
    assert requests == [{}, {"range": "bytes=5-"}]


@pytest.mark.parametrize("pin", [PIN, ""], ids=["changed pin", "unpinned"])
def test_restart_without_matching_pin(cache, pin):
    dest, requests, fetch = cache
    cut_transfer(cache, pin=pin)
    replacement = b"replacement"
    expected = hashlib.sha256(replacement).hexdigest()
    assert fetch(Reply(replacement), pin=expected if pin else "")["sha256"] == expected
    assert dest.read_bytes() == replacement
    assert requests == [{}, {}]
