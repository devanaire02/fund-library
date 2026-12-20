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
import unicodedata
from typing import NamedTuple

from pipeline import net, store

URL = "https://api.openfigi.com/v3/mapping"
BATCH_KEYLESS, BATCH_KEYED = 10, 100
GAP_KEYLESS, GAP_KEYED = 2.5, 0.25      # seconds between requests: 25/min keyless, 250/min with a key
STALE_DAYS = 30

LEI_RE = re.compile(r"^[A-Z0-9]{18}[0-9]{2}$")
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
CUSIP_RE = re.compile(r"^[A-Z0-9]{9}$")
DROP = frozenset("INC CORP CORPORATION CO LTD PLC SA AG NV HOLDINGS CLASS CL A B C COM".split())


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _now() -> float:
    return time.monotonic()


def normalize_name(name: str | None) -> str:
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    words = re.sub(r"[^A-Z0-9]+", " ", text.upper()).split()
    full = " ".join(words)
    while words and words[-1] in DROP:
        words.pop()
    return " ".join(words) or full


def issuer_key(pos: dict, idrow: dict | None) -> str:
    """One stable key per issuer, first usable step wins (a step is skipped if empty after normalizing):

    1. a valid issuer LEI;
    2. N:{OpenFIGI's name} - uniform across funds, so share classes (GOOG/GOOGL) merge without an LEI;
    3. F:{figi};  4. T:{ticker}  (per security, so these only split classes: they rank below the name);
    5. N:{name as filed};  6. N:{title};
    7. U:{isin or cusip};  8. U:{series_key}:{n}, unique per position (ValueError if absent).
    """
    lei = (pos.get("lei") or "").strip().upper()
    if LEI_RE.match(lei):
        return lei
    idrow = idrow or {}
    n = normalize_name(idrow.get("name"))
    if n:
        return f"N:{n}"
    if idrow.get("figi"):
        return f"F:{idrow['figi']}"
    if idrow.get("ticker"):
        return f"T:{idrow['ticker']}"
    for field in ("name", "title"):
        n = normalize_name(pos.get(field))
        if n:
            return f"N:{n}"
    ident = pos.get("isin") or pos.get("cusip")
    if ident:
        return f"U:{ident}"
    if pos.get("series_key") is not None and pos.get("n") is not None:
        return f"U:{pos['series_key']}:{pos['n']}"
    raise ValueError("position has nothing to key an issuer on")


# A security's issuer, or a ticker's company, is the one that holds at least two thirds of the registrants claiming it:
# a filer's stray LEI or one odd listing must not split a company, but a real split (3 to 2) stays unresolved.
MAJORITY = 2 / 3
# A position's own valid LEI gives way only when at least this many registrants name the majority LEI: one or two
# filers agreeing is too little to overrule what another filer stated about its own holding.
MIN_OVERRIDE = 3

# Votes are counted in registrants, not position rows: a fund family files many series under one CIK and repeats one
# data vendor's error in each, and a fund can list one holding in several lot rows. A position's registrant is the CIK
# of its fund's latest filing (leading zeros dropped, so the bulk file and a filing agree), else the series itself.
REGISTRANT_JOIN = ("LEFT JOIN funds reg_f ON reg_f.series_key = p.series_key "
                   "LEFT JOIN filings reg_g ON reg_g.accession = reg_f.accession")
REGISTRANT = "COALESCE('C' || NULLIF(ltrim(TRIM(reg_g.cik), '0'), ''), 'S' || p.series_key)"


class Majority(NamedTuple):
    lei: str
    registrants: int        # how many registrants name it


def majority(counts) -> str | None:
    """The claim with the most votes, if it holds at least MAJORITY of them all; else None.

    `counts` maps a claim to its number of votes. Ties for the top go to the smallest claim, so a rerun agrees."""
    total = sum(counts.values())
    if total <= 0:
        return None
    top = min(counts, key=lambda k: (-counts[k], k))
    return top if counts[top] / total >= MAJORITY - 1e-12 else None


def figi_leis(conn) -> dict[str, Majority]:
    """{FIGI: (LEI, registrants)} for every security whose registrants name one issuer LEI by a MAJORITY of them."""
    claims: dict[str, dict[str, int]] = {}
    for figi, lei, n in conn.execute(
            f"""SELECT m.figi, UPPER(TRIM(p.lei)), COUNT(DISTINCT {REGISTRANT})
                FROM positions p JOIN idmap m ON m.id = COALESCE(p.isin, p.cusip) {REGISTRANT_JOIN}
                WHERE m.figi IS NOT NULL AND p.lei IS NOT NULL GROUP BY m.figi, UPPER(TRIM(p.lei))"""):
        if LEI_RE.match(lei):
            claims.setdefault(figi, {})[lei] = n
    out = {}
    for figi, c in claims.items():
        lei = majority(c)
        if lei:
            out[figi] = Majority(lei, c[lei])
    return out


def position_key(pos: dict, idrow: dict | None, figi_lei: dict[str, Majority]) -> str:
    """`issuer_key`, after giving a position its security's MAJORITY issuer LEI (see `figi_leis`).

    A position with no valid LEI of its own takes the majority LEI. One whose own valid LEI disagrees takes it only when
    at least MIN_OVERRIDE registrants name it. With no majority the position keeps what it filed. The rollup, the
    securities table and the size-and-style grid all key positions here."""
    figi = (idrow or {}).get("figi")
    maj = figi_lei.get(figi) if figi else None
    if maj:
        own = (pos.get("lei") or "").strip().upper()
        if not LEI_RE.match(own) or (own != maj.lei and maj.registrants >= MIN_OVERRIDE):
            pos = {**pos, "lei": maj.lei}
    return issuer_key(pos, idrow)


PRIORITY_TICKERS = ("VTI", "VXUS")      # the two funds the size-and-style grid is built from


def pending(conn, limit: int, priority_only: bool = False) -> list[tuple[str, str]]:
    """Identifiers still to map. The ones VTI and VXUS hold come first (the grid needs them), then the rest; each group A to Z.

    `priority_only` keeps just the ones VTI and VXUS hold."""
    cutoff = (dt.date.today() - dt.timedelta(days=STALE_DAYS)).isoformat()
    first = {s for (s,) in conn.execute(
        f"SELECT series_key FROM tickers WHERE series_key IS NOT NULL AND ticker IN ({','.join('?' * len(PRIORITY_TICKERS))})",
        PRIORITY_TICKERS)}
    rows = conn.execute(
        """SELECT DISTINCT p.isin, p.cusip, p.series_key FROM positions p
           WHERE (p.asset_cat IN ('EC','EP','STIV') OR p.issuer_cat = 'RF')
             AND (p.isin IS NOT NULL OR p.cusip IS NOT NULL)""").fetchall()
    cands: dict[tuple[str, str], int] = {}              # (type, value) -> 0 if a priority fund holds it, else 1
    for isin, cusip, series in rows:
        if isin and ISIN_RE.match(isin):
            cand = ("ID_ISIN", isin)
        elif cusip and CUSIP_RE.match(cusip):
            cand = ("ID_CUSIP", cusip)
        else:
            continue
        cands[cand] = min(cands.get(cand, 1), 0 if series in first else 1)
    out = []
    for (t, v), prio in sorted(cands.items(), key=lambda c: (c[1], c[0][1])):
        if priority_only and prio:
            break
        m = conn.execute("SELECT figi, mapped FROM idmap WHERE id=?", (v,)).fetchone()
        if m is None or (m[0] is None and m[1] < cutoff):
            out.append((t, v))
        if len(out) >= limit:
            break
    return out


def _pick(entry: dict) -> dict | None:
    """Result row for one job entry, or None when it is an error or unknown shape (retry later)."""
    if "error" in entry:
        return None
    data = entry.get("data")
    if not data:
        if "warning" not in entry:                 # unknown shape: retry later
            return None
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
    start, mapped, stopped = _now(), 0, None
    for i in range(0, len(todo), size):
        if _now() - start >= budget_s:
            break
        if i:
            _sleep(gap)
        try:
            got = map_openfigi(todo[i:i + size], api_key)
        except net.FetchError as e:
            stopped = f"OpenFIGI request failed ({e.status})" if e.status is not None else "OpenFIGI request failed"
            break
        with store.transaction(conn):
            for ident, r in got.items():
                conn.execute("INSERT OR REPLACE INTO idmap(id, figi, ticker, name, exch, market_sector, sec_type, mapped) "
                             "VALUES(?,?,?,?,?,?,?,?)",
                             (ident, r["figi"], r["ticker"], r["name"], r["exch"], r["market_sector"], r["sec_type"], today))
        mapped += len(got)
    out = {"mapped": mapped, "remaining": len(pending(conn, 10**6))}
    if stopped:
        out["stopped"] = stopped                  # a failed request ended the run early; the budget running out does not
    return out
