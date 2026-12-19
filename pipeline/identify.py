"""Identifiers: issuer keys and OpenFIGI mapping.

`issuer_key` gives every held stock one stable key, so two share classes of one
company (GOOG, GOOGL) combine when holdings are summed across funds.
`map_openfigi` / `run` turn ISINs and CUSIPs into FIGIs and tickers, a little each
run, inside a time budget. The key comes from env OPENFIGI_API_KEY and is never logged.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import time

from pipeline import net, store

URL = "https://api.openfigi.com/v3/mapping"
BATCH_KEYLESS, BATCH_KEYED = 10, 100
GAP_KEYLESS, GAP_KEYED = 2.5, 0.25      # seconds between requests: 25/min keyless, 250/min with a key
STALE_DAYS = 30

LEI_RE = re.compile(r"^[A-Z0-9]{18}[0-9]{2}$")
DROP = frozenset("INC CORP CORPORATION CO LTD PLC SA AG NV HOLDINGS CLASS CL A B C COM".split())


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _now() -> float:
    return time.monotonic()


def normalize_name(name: str | None) -> str:
    words = re.sub(r"[^A-Z0-9]+", " ", (name or "").upper()).split()
    full = " ".join(words)
    while words and words[-1] in DROP:
        words.pop()
    return " ".join(words) or full


def issuer_key(pos: dict, idrow: dict | None) -> str:
    lei = (pos.get("lei") or "").strip().upper()
    if LEI_RE.match(lei):
        return lei
    idrow = idrow or {}
    if idrow.get("figi"):
        return f"F:{idrow['figi']}"
    if idrow.get("ticker"):
        return f"T:{idrow['ticker']}"
    return f"N:{normalize_name(pos.get('name'))}"


def pending(conn, limit: int) -> list[tuple[str, str]]:
    cutoff = (dt.date.today() - dt.timedelta(days=STALE_DAYS)).isoformat()
    rows = conn.execute(
        """SELECT DISTINCT CASE WHEN p.isin IS NOT NULL THEN 'ID_ISIN' ELSE 'ID_CUSIP' END,
                           COALESCE(p.isin, p.cusip) AS ident
           FROM positions p LEFT JOIN idmap m ON m.id = COALESCE(p.isin, p.cusip)
           WHERE (p.asset_cat IN ('EC','EP','STIV') OR p.issuer_cat = 'RF')
             AND COALESCE(p.isin, p.cusip) IS NOT NULL
             AND (m.id IS NULL OR (m.figi IS NULL AND m.mapped < ?))
           ORDER BY ident LIMIT ?""", (cutoff, limit)).fetchall()
    return [(t, v) for t, v in rows]


def _pick(entry: dict) -> dict | None:
    """Result row for one job entry, or None when the entry is an error (retry later)."""
    if "error" in entry:
        return None
    data = entry.get("data") or []
    if not data:                                   # {"warning": ...}: definitively not found
        return {"figi": None, "ticker": None, "name": None, "exch": None, "market_sector": None, "sec_type": None}
    best = next((d for d in data if d.get("exchCode") == "US"), data[0])
    return {"figi": best.get("compositeFIGI") or best.get("figi"), "ticker": best.get("ticker"),
            "name": best.get("name"), "exch": best.get("exchCode"),
            "market_sector": best.get("marketSector"), "sec_type": best.get("securityType")}


def map_openfigi(jobs: list[tuple[str, str]], api_key: str | None) -> dict[str, dict]:
    """Map identifiers; raises net.FetchError if a batch fails. Error entries are left out."""
    size, gap = (BATCH_KEYED, GAP_KEYED) if api_key else (BATCH_KEYLESS, GAP_KEYLESS)
    headers = {"X-OPENFIGI-APIKEY": api_key} if api_key else None
    out: dict[str, dict] = {}
    for i in range(0, len(jobs), size):
        if i:
            _sleep(gap)
        batch = jobs[i:i + size]
        resp = net.post_json(URL, [{"idType": t, "idValue": v} for t, v in batch], headers)
        for (_, value), entry in zip(batch, resp):
            row = _pick(entry)
            if row is not None:
                out[value] = row
    return out


def run(conn, budget_s: int = 1200) -> dict:
    api_key = os.environ.get("OPENFIGI_API_KEY") or None
    size, gap = (BATCH_KEYED, GAP_KEYED) if api_key else (BATCH_KEYLESS, GAP_KEYLESS)
    todo = pending(conn, 10**6)
    today = dt.date.today().isoformat()
    start, mapped = _now(), 0
    for i in range(0, len(todo), size):
        if _now() - start >= budget_s:
            break
        if i:
            _sleep(gap)
        try:
            got = map_openfigi(todo[i:i + size], api_key)
        except net.FetchError:
            break
        with store.transaction(conn):
            for ident, r in got.items():
                conn.execute("INSERT OR REPLACE INTO idmap(id, figi, ticker, name, exch, market_sector, sec_type, mapped) "
                             "VALUES(?,?,?,?,?,?,?,?)",
                             (ident, r["figi"], r["ticker"], r["name"], r["exch"], r["market_sector"], r["sec_type"], today))
        mapped += len(got)
    return {"mapped": mapped, "remaining": len(pending(conn, 10**6))}
