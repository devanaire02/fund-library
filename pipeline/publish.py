"""Turn the state database into the static site (schema 1): manifest, tickers, fees, tax, stocks, regions, one h/ file per fund.

Nothing leaves here that carries a CUSIP or ISIN: every document is checked, and a fund document that fails is
dropped (and counted) rather than published. A failure in a global file stops the run.
"""
from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import shutil
import time
from datetime import date, datetime, timezone
from pathlib import Path

from pipeline import classify, fresh, idcheck, names, rollup, taxdata

log = logging.getLogger(__name__)

SCHEMA = 1
PROGRESS_EVERY = 1000      # a progress line every this many fund documents
ATTRIBUTION = "Some ETF holdings: TickerInside (tickerinside.com), CC BY 4.0"
FEE_KEYS = (("g", "gross"), ("n", "net"), ("wv", "waiver"), ("we", "waiver_end"), ("b1", "b12"), ("af", "aff"),
            ("fl", "front_load"), ("dl", "deferred_load"), ("to", "turnover"), ("x10", "ex10"), ("ib", "int_borrow"),
            ("d", "filed"), ("url", "url"), ("src", "src"))
# The identifier checks live in idcheck, shared with the rollup's scrub; these names stay for callers and tests.
_OWN, _RUN, _lei_ok, _cusip_ok, _isin_ok = idcheck.OWN, idcheck.RUN, idcheck.lei_ok, idcheck.cusip_ok, idcheck.isin_ok


def file_name(series_key: str) -> str:
    return "h/" + series_key.replace(":", "_") + ".json"


Banned = idcheck.Banned


def check(node, banned: Banned, key: str | None = None) -> None:
    """Raise ValueError for a key named cusip/isin, a string holding a banned identifier (a `url` value is exempt), or a non-finite number."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and k.lower() in ("cusip", "isin"):
                raise ValueError(f"key named {k.lower()}")
            check(v, banned, k)
    elif isinstance(node, (list, tuple)):
        for v in node:
            check(v, banned, key)
    elif isinstance(node, float):
        if not math.isfinite(node):
            raise ValueError("number is not finite")
    elif isinstance(node, str):
        if key != "url" and banned.in_text(node):
            raise ValueError(f"a CUSIP or ISIN appears in a text value (key {key!r})")


def _dump(doc) -> str:
    return json.dumps(doc, separators=(",", ":"), allow_nan=False)


def _tickers(conn) -> dict:
    out = {}
    for t, s, c, k, filed, asset, cik in conn.execute(
            "SELECT t.ticker, t.series_key, t.class_id, t.kind, COALESCE(t.name, f.name), t.asset, t.cik FROM tickers t "
            "LEFT JOIN funds f ON f.series_key = t.series_key ORDER BY t.ticker"):
        n, nf = names.publish(filed, cik=cik, ticker=t, class_id=c)      # n is how the name reads, nf the name as filed
        row = {"s": s, "c": c, "k": k, "n": n, "nf": nf, "asset": asset}
        out[t] = {a: b for a, b in row.items() if b is not None}
    return out


def _fees(conn) -> dict:
    cols = ", ".join(c for _, c in FEE_KEYS)
    return {r[0]: dict(zip((a for a, _ in FEE_KEYS), r[1:]))
            for r in conn.execute(f"SELECT class_id, {cols} FROM fees ORDER BY class_id")}


FOREIGN_LINE = re.compile(r"\.[A-Z]{2}$")     # CODE.XX: CODE on market XX, not a plain US line (BRK.B is a share class)


def _stocks(conn, banned: idcheck.Banned) -> dict:
    """Ticker to the company an individual US-listed stock belongs to: `{k: company key, n, c, sec, sz, ss}`.

    The key is the one a fund's h/ document gives that company, so a page can put a client's stock and the same company
    inside a fund together. One entry per plain US ticker (a `CODE.XX` line, a ticker in tickers.json and a ticker whose
    registrants name no clear company are left out). Tickers are written as the fund files compare them (`BRK.B`, not
    `BRK/B`). Anything unknown is left out of the entry, never written as 0."""
    index = rollup.Tickers(conn)
    funds = {rollup.norm_ticker(t) for (t,) in conn.execute("SELECT ticker FROM tickers")}
    sec = {r[0]: r[1:] for r in conn.execute("SELECT key, name, sector, country, size, style FROM securities")}
    out = {}
    for (raw,) in conn.execute("SELECT DISTINCT ticker FROM listings WHERE country = 'US' AND ticker IS NOT NULL ORDER BY ticker"):
        t = rollup.norm_ticker(raw)
        if not t or t in out or t in funds or FOREIGN_LINE.search(t) or banned.flags(t):
            continue
        key = fresh._choose(index.plain(t))        # the company the fresh ETF layer gives this ticker line
        if key is None or banned.flags(key):
            continue
        name, sector, country, size, style = sec.get(key) or (None,) * 5
        row = {"k": key, "n": banned.scrub((name or "").strip() or None),
               "c": classify.home_country((country or "").strip().upper() or None),
               "sec": sector if sector in classify.SECTORS else None, "sz": size or None,
               "ss": (size + style) if size and style else None}
        out[t] = {a: b for a, b in row.items() if b is not None}
    return out


def _index(built: str) -> str:
    text = ("The A.A.I. fund library: fund holdings, costs and tax inputs for client-education tools, rebuilt each day from "
            "SEC filings (N-PORT holdings, prospectus fee and return data, company facts), with identifier mapping from "
            "OpenFIGI, headquarters country from GLEIF and Wikidata, and trailing yields calculated from Tiingo prices. "
            f"Built {built}. {ATTRIBUTION}. The files are manifest.json, tickers.json, fees.json, tax.json, stocks.json, regions.json and h/.")
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>A.A.I. fund library</title></head>'
            f"<body><p>{html.escape(text)}</p></body></html>\n")


def _empty(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for child in out.iterdir():
        shutil.rmtree(child) if child.is_dir() else child.unlink()


def write_site(conn, out: Path, sources: dict, today: date | None = None) -> dict:
    """Write the whole site under `out` (emptied first) and return the manifest."""
    out = Path(out)
    now = datetime.now(timezone.utc)
    today = today or now.date()
    banned = Banned(conn)
    docs = {"tickers": _tickers(conn), "fees": _fees(conn), "tax": taxdata.doc(conn),
            "stocks": _stocks(conn, banned), "regions": classify.regions()}
    for name, doc in docs.items():
        try:
            check(doc, banned)
        except ValueError as e:
            raise ValueError(f"{name}.json: {e}") from None
    sources = {k: dict(v) for k, v in sources.items()}
    sources.setdefault("tickerinside", {})["attribution"] = ATTRIBUTION
    built = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {"schema": SCHEMA, "version": f"{today.isoformat()}.{os.environ.get('GITHUB_RUN_NUMBER') or 0}",
                "built": built, "sources": sources, "counts": {}}
    check(manifest, banned)

    _empty(out)
    (out / "h").mkdir()
    funds = dropped = 0
    start = time.monotonic()
    for key, doc in rollup.all_funds(conn, today, banned=banned):
        try:
            check(doc, banned)
            body = _dump(doc)
        except ValueError as e:
            dropped += 1
            log.warning("h/%s dropped: %s", key, e)
            continue
        (out / file_name(key)).write_text(body, encoding="utf-8")
        funds += 1
        if funds % PROGRESS_EVERY == 0:
            log.info("publish: %d funds built so far, %.1f s", funds, time.monotonic() - start)
    log.info("publish: %d funds built (%d dropped) in %.1f s", funds, dropped, time.monotonic() - start)
    for name, doc in docs.items():
        (out / f"{name}.json").write_text(_dump(doc), encoding="utf-8")
    (out / "index.html").write_text(_index(built), encoding="utf-8")
    manifest["counts"] = {"tickers": len(docs["tickers"]), "funds": funds, "fees": len(docs["fees"]),
                          "securities": conn.execute("SELECT count(*) FROM securities").fetchone()[0],
                          "stocks": len(docs["stocks"]), "dropped": dropped}
    (out / "manifest.json").write_text(_dump(manifest), encoding="utf-8")
    return manifest
