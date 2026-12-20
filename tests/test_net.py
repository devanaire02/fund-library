import time

import pytest

from pipeline import net


class FakeResp:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]


def test_sec_requires_user_agent(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        net.get("https://www.sec.gov/files/company_tickers_mf.json")


def test_throttle_spaces_sec_requests(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "test")
    stamps = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: stamps.append(time.monotonic()) or FakeResp(200, b"{}"))
    for _ in range(3):
        net.get("https://data.sec.gov/x")
    assert stamps[2] - stamps[0] >= 0.39


def test_retries_then_raises(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "test")
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    calls = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: calls.append(1) or FakeResp(503, b""))
    with pytest.raises(net.FetchError) as e:
        net.get("https://www.sec.gov/x")
    assert e.value.status == 503 and len(calls) == 4


def test_non_sec_host_uses_tool_agent(monkeypatch):
    seen = {}
    monkeypatch.setattr(net, "_open", lambda req, timeout: seen.update(ua=req.get_header("User-agent")) or FakeResp(200, b"{}"))
    net.get("https://api.gleif.org/x")
    assert seen["ua"].startswith("aai-fund-library")


def test_gunzips_when_server_sends_gzip(monkeypatch):
    import gzip
    monkeypatch.setattr(net, "_open", lambda req, timeout: FakeResp(200, gzip.compress(b'{"a":1}'), {"Content-Encoding": "gzip"}))
    assert net.get_json("https://api.gleif.org/x") == {"a": 1}


def test_404_is_not_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: calls.append(1) or FakeResp(404, b""))
    with pytest.raises(net.FetchError) as e:
        net.get("https://api.gleif.org/x")
    assert e.value.status == 404 and len(calls) == 1


def test_retry_after_is_honored_and_capped(monkeypatch):
    waits = []
    monkeypatch.setattr(net, "_sleep", waits.append)
    replies = iter([FakeResp(429, b"", {"Retry-After": "500"}), FakeResp(200, b"ok")])
    monkeypatch.setattr(net, "_open", lambda req, timeout: next(replies))
    assert net.get("https://api.gleif.org/x") == b"ok"
    assert 60 in waits


def test_truncated_read_is_retried_then_fetch_error(monkeypatch):
    import http.client
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    calls = []

    def boom(req, timeout):
        calls.append(1)
        raise http.client.IncompleteRead(b"par", 10)

    monkeypatch.setattr(net, "_open", boom)
    with pytest.raises(net.FetchError) as e:
        net.get("https://api.gleif.org/x")
    assert e.value.status is None and len(calls) == 4


def test_sec_hosts_share_one_rate_limit(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "test")
    stamps = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: stamps.append(time.monotonic()) or FakeResp(200, b"{}"))
    for url in ("https://www.sec.gov/a", "https://data.sec.gov/b", "https://www.sec.gov/c", "https://data.sec.gov/d"):
        net.get(url)
    assert stamps[3] - stamps[0] >= 0.59


def test_other_sec_hosts_are_throttled_too(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "test")
    stamps = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: stamps.append(time.monotonic()) or FakeResp(200, b"{}"))
    for _ in range(3):
        net.get("https://efts.sec.gov/x")
    assert stamps[2] - stamps[0] >= 0.39


class StreamResp:
    """A response whose body comes in chunks; `fail_after` makes the read raise mid-stream."""

    def __init__(self, status, chunks, fail_after=None):
        self.status = status
        self.headers = {}
        self._chunks = list(chunks)
        self._fail_after = fail_after
        self._sent = 0

    def read(self, n=-1):
        if self._fail_after is not None and self._sent >= self._fail_after:
            raise OSError("connection reset")
        if not self._chunks:
            return b""
        self._sent += 1
        return self._chunks.pop(0)

    def close(self):
        pass


def test_download_streams_to_file(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_open", lambda req, timeout: StreamResp(200, [b"abc", b"defg"]))
    dest = tmp_path / "sub" / "f.zip"
    assert net.download("https://api.gleif.org/x", dest) == 7
    assert dest.read_bytes() == b"abcdefg"


def test_download_deletes_partial_file_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    monkeypatch.setattr(net, "_open", lambda req, timeout: StreamResp(200, [b"abc", b"def"], fail_after=1))
    dest = tmp_path / "f.zip"
    with pytest.raises(net.FetchError):
        net.download("https://api.gleif.org/x", dest)
    assert not dest.exists()


def test_download_404_not_retried_and_leaves_nothing(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: calls.append(1) or StreamResp(404, []))
    dest = tmp_path / "f.zip"
    with pytest.raises(net.FetchError) as e:
        net.download("https://api.gleif.org/x", dest)
    assert e.value.status == 404 and len(calls) == 1 and not dest.exists()


def test_download_retries_a_503_then_succeeds(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    answers = [StreamResp(503, []), StreamResp(200, [b"ok"])]
    monkeypatch.setattr(net, "_open", lambda req, timeout: answers.pop(0))
    dest = tmp_path / "f.zip"
    assert net.download("https://api.gleif.org/x", dest) == 2


# ---- fix round 1: short bodies, closing, and the real _open -------------------

class Closable:
    def __init__(self, status, chunks=(), headers=None, fail_after=None):
        self.status, self.headers = status, headers or {}
        self._chunks, self._fail_after, self._n = list(chunks), fail_after, 0
        self.closed = False

    def read(self, n=-1):
        if self._fail_after is not None and self._n >= self._fail_after:
            raise OSError("reset")
        self._n += 1
        if n < 0:
            data, self._chunks = b"".join(self._chunks), []
            return data
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        self.closed = True


def _serve(answers):
    out = []
    return out, (lambda req, timeout: out.append(answers.pop(0)) or out[-1])


def test_download_short_body_retries_then_succeeds(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    got, op = _serve([Closable(200, [b"abc"], {"Content-Length": "10"}),
                      Closable(200, [b"0123456789"], {"Content-Length": "10"})])
    monkeypatch.setattr(net, "_open", op)
    dest = tmp_path / "f.zip"
    assert net.download("https://api.gleif.org/x", dest) == 10
    assert dest.read_bytes() == b"0123456789" and all(r.closed for r in got)


def test_download_short_body_every_attempt_fails_and_leaves_no_file(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    got, op = _serve([Closable(200, [b"abc"], {"Content-Length": "10"}) for _ in range(4)])
    monkeypatch.setattr(net, "_open", op)
    dest = tmp_path / "f.zip"
    with pytest.raises(net.FetchError) as e:
        net.download("https://api.gleif.org/x", dest)
    assert e.value.status is None and not dest.exists() and len(got) == 4


def test_download_zero_bytes_when_more_promised_is_a_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    got, op = _serve([Closable(200, [], {"Content-Length": "10"}) for _ in range(4)])
    monkeypatch.setattr(net, "_open", op)
    with pytest.raises(net.FetchError):
        net.download("https://api.gleif.org/x", tmp_path / "f.zip")


def test_request_closes_on_success_non_2xx_and_failures(monkeypatch):
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    got, op = _serve([Closable(200, [b"ok"])])
    monkeypatch.setattr(net, "_open", op)
    assert net.get("https://api.gleif.org/x") == b"ok" and got[0].closed
    got, op = _serve([Closable(404)])
    monkeypatch.setattr(net, "_open", op)
    with pytest.raises(net.FetchError):
        net.get("https://api.gleif.org/x")
    assert got[0].closed
    # mid-body failure, then a retry that succeeds; a 503 in between
    got, op = _serve([Closable(200, [b"x"], fail_after=0), Closable(503), Closable(200, [b"fine"])])
    monkeypatch.setattr(net, "_open", op)
    assert net.get("https://api.gleif.org/x") == b"fine"
    assert len(got) == 3 and all(r.closed for r in got)


def test_real_open_over_loopback(monkeypatch):
    import gzip
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/ok":
                body, extra = b"hello", {}
            elif self.path == "/gz":
                body, extra = gzip.compress(b'{"a": 1}'), {"Content-Encoding": "gzip"}
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        assert net.get(base + "/ok") == b"hello"
        assert net.get_json(base + "/gz") == {"a": 1}
        with pytest.raises(net.FetchError) as e:
            net.get(base + "/missing")
        assert e.value.status == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_attempts_one_makes_a_single_request(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "test")
    monkeypatch.setattr(net, "_sleep", lambda s: None)
    calls = []
    monkeypatch.setattr(net, "_open", lambda req, timeout: calls.append(1) or FakeResp(503, b""))
    with pytest.raises(net.FetchError) as e:
        net.get_json("https://www.sec.gov/x", attempts=1)
    assert e.value.status == 503 and len(calls) == 1


# ---- an error carries what the server said, for callers that need to tell replies apart -----

def test_fetch_error_carries_content_type_and_start_of_body(monkeypatch):
    page = b"<!DOCTYPE html><html>" + b"x" * 10000
    monkeypatch.setattr(net, "_open", lambda req, timeout: FakeResp(403, page, {"Content-Type": "text/html"}))
    with pytest.raises(net.FetchError) as e:
        net.get("https://unthrottled.example/x")
    assert e.value.status == 403 and e.value.content_type == "text/html" and e.value.body == page[:4096]


def test_fetch_error_body_is_gunzipped(monkeypatch):
    import gzip
    xml = b'<?xml version="1.0"?><Error><Code>AccessDenied</Code></Error>'
    monkeypatch.setattr(net, "_open", lambda req, timeout: FakeResp(
        403, gzip.compress(xml), {"Content-Type": "application/xml", "Content-Encoding": "gzip"}))
    with pytest.raises(net.FetchError) as e:
        net.get("https://unthrottled.example/x")
    assert e.value.body == xml and e.value.content_type == "application/xml"


def test_fetch_error_without_detail_reads_as_before():
    e = net.FetchError(404, "u")
    assert (e.status, e.url, e.content_type, e.body) == (404, "u", None, None)
    assert str(e) == "fetch failed: status=404 url=u"


def test_download_error_carries_the_body(monkeypatch, tmp_path):
    monkeypatch.setattr(net, "_open", lambda req, timeout: StreamResp(403, [b"<html>no</html>"]))
    with pytest.raises(net.FetchError) as e:
        net.download("https://unthrottled.example/x", tmp_path / "f.zip")
    assert e.value.status == 403 and e.value.body == b"<html>no</html>" and not (tmp_path / "f.zip").exists()


def test_an_unreadable_error_body_still_raises_the_status(monkeypatch):
    monkeypatch.setattr(net, "_open", lambda req, timeout: StreamResp(403, [b"x"], fail_after=0))
    with pytest.raises(net.FetchError) as e:
        net.get("https://unthrottled.example/x")
    assert e.value.status == 403 and e.value.body is None
