"""The one place the pipeline talks to the network.

Per-host throttle, retries with backoff, gzip handling and the SEC
User-Agent rule. Everything else imports this; nothing else imports urllib.
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import threading
import time
import zlib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

HOST_RATE = {
    "www.sec.gov": 5,
    "data.sec.gov": 5,
    "tickerinside.com": 4,
    "api.openfigi.com": 4,
    "api.gleif.org": 2,
    "query.wikidata.org": 1,
    "api.tiingo.com": 1,
}
SEC_RATE = 5  # requests a second, shared by every *.sec.gov host
TOOL_AGENT = "aai-fund-library (+https://github.com/devanaire02/fund-library)"
RETRY_STATUS = {429, 500, 502, 503, 504}
ATTEMPTS = 4
BACKOFF = (2, 4, 8)
MAX_RETRY_AFTER = 60

_lock = threading.Lock()
_next_slot: dict[str, float] = {}


ERROR_BODY_BYTES = 4096   # how much of an error reply a FetchError keeps


class FetchError(Exception):
    """A request that failed. For an error status the server's Content-Type and the start of its reply (at most
    ERROR_BODY_BYTES, decompressed) come along, so a caller can tell a missing file from a refusal page."""

    def __init__(self, status: int | None, url: str, content_type: str | None = None, body: bytes | None = None):
        super().__init__(f"fetch failed: status={status} url={url}")
        self.status = status
        self.url = url
        self.content_type = content_type
        self.body = body


class _Resp:
    """A response whose body is read on demand: `read()` for all of it, `read(n)` for a chunk."""

    def __init__(self, status: int, headers, raw):
        self.status = status
        self.headers = headers
        self._raw = raw

    def read(self, n: int = -1) -> bytes:
        return self._raw.read() if n < 0 else self._raw.read(n)

    def close(self) -> None:
        self._raw.close()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _open(req: urllib.request.Request, timeout: int):
    """Wrap urlopen. HTTP error statuses come back as responses, not raises. The caller closes it."""
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return _Resp(r.status, r.headers, r)
    except urllib.error.HTTPError as e:
        return _Resp(e.code, e.headers, e)


def _error_detail(resp) -> tuple[str | None, bytes | None]:
    """(Content-Type, start of the body) of an error reply. Best effort: a body that cannot be read is None."""
    headers = getattr(resp, "headers", None)
    ctype = headers.get("Content-Type") if headers else None
    try:
        enc = (headers.get("Content-Encoding") or "").lower() if headers else ""
        raw = resp.read(16 * ERROR_BODY_BYTES if enc == "gzip" else ERROR_BODY_BYTES)
        if enc == "gzip" and raw:
            raw = zlib.decompressobj(wbits=31).decompress(raw, ERROR_BODY_BYTES)
        return ctype, bytes(raw[:ERROR_BODY_BYTES])
    except Exception:       # a reply cut short, or a body that is not what it claims: the status is what matters
        return ctype, None


def _close(resp) -> None:
    close = getattr(resp, "close", None)
    if close:
        try:
            close()
        except OSError:
            pass


def _is_sec(host: str) -> bool:
    return host == "sec.gov" or host.endswith(".sec.gov")


def _user_agent(host: str) -> str:
    if _is_sec(host):
        ua = os.environ.get("SEC_USER_AGENT", "").strip()
        if not ua:
            raise RuntimeError("SEC_USER_AGENT is not set")
        return ua
    return TOOL_AGENT


def _throttle(host: str) -> None:
    sec = _is_sec(host)
    rate = HOST_RATE.get(host) or (SEC_RATE if sec else None)
    if not rate:
        return
    key = "sec.gov" if sec else host  # SEC's limit is per requester, across all its hosts
    gap = 1.0 / rate
    with _lock:
        now = time.monotonic()
        slot = max(now, _next_slot.get(key, 0.0))
        _next_slot[key] = slot + gap
    if slot > now:
        _sleep(slot - now)


def _retry_after(headers) -> float | None:
    try:
        v = headers.get("Retry-After") if headers else None
        return min(float(v), MAX_RETRY_AFTER) if v is not None else None
    except (TypeError, ValueError):
        return None


def request(url: str, *, method: str = "GET", headers: dict | None = None,
            data: bytes | None = None, timeout: int = 60,
            attempts: int | None = None) -> tuple[int, Any, bytes]:
    """Returns (status, response headers, body). Raises FetchError on failure.

    `attempts` caps the tries (default ATTEMPTS); attempts=1 makes exactly one HTTP request."""
    n_attempts = ATTEMPTS if attempts is None else max(1, attempts)
    host = urlparse(url).hostname or ""
    hdrs = {"User-Agent": _user_agent(host), "Accept-Encoding": "gzip"}
    hdrs.update(headers or {})
    last_status: int | None = None
    for attempt in range(n_attempts):
        _throttle(host)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        wait = None
        resp = None
        try:
            resp = _open(req, timeout)
            last_status = resp.status
            if 200 <= resp.status < 300:
                body = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower() if resp.headers else ""
                headers_out = resp.headers
                status = resp.status
            else:
                if resp.status not in RETRY_STATUS:
                    raise FetchError(resp.status, url, *_error_detail(resp))
                wait = _retry_after(resp.headers)
                body = None
        except (OSError, http.client.HTTPException):  # URLError, timeouts, SSL, a body cut short
            last_status = None
            body = None
        finally:
            _close(resp)
        if body is not None:
            if enc == "gzip" and body:
                body = gzip.decompress(body)
            return status, headers_out, body
        if attempt == n_attempts - 1:
            break
        _sleep(wait if wait is not None else BACKOFF[attempt])
    raise FetchError(last_status, url)


def get(url: str, *, headers: dict | None = None, timeout: int = 60, attempts: int | None = None) -> bytes:
    return request(url, headers=headers, timeout=timeout, attempts=attempts)[2]


def get_json(url: str, **kw) -> Any:
    return json.loads(get(url, **kw))


def post_json(url: str, payload: Any, headers: dict | None = None) -> Any:
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    return json.loads(request(url, method="POST", headers=hdrs,
                              data=json.dumps(payload).encode())[2])


def head(url: str) -> dict:
    return dict(request(url, method="HEAD")[1])


CHUNK = 1 << 20  # 1 MiB


def _content_length(headers) -> int | None:
    try:
        v = headers.get("Content-Length") if headers else None
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def download(url: str, dest, *, headers: dict | None = None, timeout: int = 300) -> int:
    """Stream a (large) body to `dest` without holding it in memory; returns bytes written.

    Same User-Agent, throttle and retry rules as `request`. A failed attempt starts over;
    on final failure the partial file is deleted and FetchError is raised.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    host = urlparse(url).hostname or ""
    hdrs = {"User-Agent": _user_agent(host), "Accept-Encoding": "identity"}
    hdrs.update(headers or {})
    last_status: int | None = None
    try:
        for attempt in range(ATTEMPTS):
            _throttle(host)
            wait = None
            resp = None
            try:
                resp = _open(urllib.request.Request(url, headers=hdrs, method="GET"), timeout)
                last_status = resp.status
                if 200 <= resp.status < 300:
                    promised = _content_length(resp.headers)
                    written = 0
                    with open(dest, "wb") as f:
                        while True:
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            f.write(chunk)
                            written += len(chunk)
                    if promised is not None and written != promised:
                        raise http.client.IncompleteRead(b"", promised - written)  # cut short: retry
                    return written
                if resp.status not in RETRY_STATUS:
                    raise FetchError(resp.status, url, *_error_detail(resp))
                wait = _retry_after(resp.headers)
            except (OSError, http.client.HTTPException):
                last_status = None
            finally:
                if resp is not None:
                    _close(resp)
            if attempt == ATTEMPTS - 1:
                break
            _sleep(wait if wait is not None else BACKOFF[attempt])
        raise FetchError(last_status, url)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
