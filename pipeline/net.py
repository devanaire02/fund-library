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
import urllib.error
import urllib.request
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


class FetchError(Exception):
    def __init__(self, status: int | None, url: str):
        super().__init__(f"fetch failed: status={status} url={url}")
        self.status = status
        self.url = url


class _Resp:
    def __init__(self, status: int, headers, body: bytes):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _open(req: urllib.request.Request, timeout: int):
    """Wrap urlopen. HTTP error statuses come back as responses, not raises."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _Resp(r.status, r.headers, r.read())
    except urllib.error.HTTPError as e:
        body = e.read() if hasattr(e, "read") else b""
        return _Resp(e.code, e.headers, body)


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
            data: bytes | None = None, timeout: int = 60) -> tuple[int, Any, bytes]:
    """Returns (status, response headers, body). Raises FetchError on failure."""
    host = urlparse(url).hostname or ""
    hdrs = {"User-Agent": _user_agent(host), "Accept-Encoding": "gzip"}
    hdrs.update(headers or {})
    last_status: int | None = None
    for attempt in range(ATTEMPTS):
        _throttle(host)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        wait = None
        try:
            resp = _open(req, timeout)
        except (OSError, http.client.HTTPException):  # URLError, timeouts, SSL, truncated reads
            last_status = None
        else:
            last_status = resp.status
            if 200 <= resp.status < 300:
                body = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower() if resp.headers else ""
                if enc == "gzip" and body:
                    body = gzip.decompress(body)
                return resp.status, resp.headers, body
            if resp.status not in RETRY_STATUS:
                raise FetchError(resp.status, url)
            wait = _retry_after(resp.headers)
        if attempt == ATTEMPTS - 1:
            break
        _sleep(wait if wait is not None else BACKOFF[attempt])
    raise FetchError(last_status, url)


def get(url: str, *, headers: dict | None = None, timeout: int = 60) -> bytes:
    return request(url, headers=headers, timeout=timeout)[2]


def get_json(url: str, **kw) -> Any:
    return json.loads(get(url, **kw))


def post_json(url: str, payload: Any, headers: dict | None = None) -> Any:
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    return json.loads(request(url, method="POST", headers=hdrs,
                              data=json.dumps(payload).encode())[2])


def head(url: str) -> dict:
    return dict(request(url, method="HEAD")[1])
