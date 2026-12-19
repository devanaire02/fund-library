"""Tax inputs for tax.json: tax cost ratios (SEC), each fund's tax character (data/taxmix.json) and trailing yield (Tiingo)."""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

from pipeline import fees, net, store

log = logging.getLogger(__name__)

TAXMIX_PATH = Path(__file__).resolve().parent.parent / "data" / "taxmix.json"
MIX_FIELDS = ("qdi", "s199a", "ftc_pct", "ltcg", "stcg", "year", "src", "checked")
PERIODS = (1, 5, 10)
MIN_SPAN_DAYS = 300
WINDOW_DAYS = 365
FETCH_DAYS = 400
FRESH_DAYS = 30

last_skipped = 0   # taxmix tickers that doc() could not place (not in `tickers`), from the latest doc() call


def load_taxmix() -> dict:
    return json.loads(TAXMIX_PATH.read_text(encoding="utf-8")).get("funds", {})


def _day(row: dict) -> date:
    return date.fromisoformat(str(row["date"])[:10])


def ttm_yield(rows: list[dict]) -> float | None:
    """Dividends paid in the 365 days up to the last row, divided by the last close.

    Tiingo returns trading days only, so history is judged by calendar span, not row count.
    """
    try:
        rows = sorted(rows, key=_day)
    except (KeyError, ValueError, TypeError):
        return None
    if not rows:
        return None
    last = _day(rows[-1])
    if (last - _day(rows[0])).days < MIN_SPAN_DAYS:
        return None
    close = rows[-1].get("close")
    if not close or close <= 0:
        return None
    cutoff = last - timedelta(days=WINDOW_DAYS)
    paid = sum(r.get("divCash") or 0 for r in rows if _day(r) > cutoff)
    return paid / close


def tcr_rows(conn) -> dict[str, dict]:
    out: dict[str, dict] = {}
    q = "SELECT class_id, years, before_tax, after_dist, filed FROM returns ORDER BY class_id, years"
    for cid, years, before, after, filed in conn.execute(q):
        if years not in PERIODS or before is None or after is None:
            continue
        e = out.setdefault(cid, {"tcr": {}, "d": None})
        e["tcr"][str(years)] = fees.tcr(before, after)
        if filed and (e["d"] is None or filed > e["d"]):
            e["d"] = filed
    return out


def _class_of_ticker(conn) -> dict[str, str]:
    return {t: c for t, c in conn.execute("SELECT ticker, class_id FROM tickers WHERE class_id IS NOT NULL")}


def doc(conn) -> dict:
    global last_skipped
    out = tcr_rows(conn)
    taxmix = load_taxmix()
    series = {t: s for t, s in conn.execute("SELECT ticker, series_key FROM tickers WHERE series_key IS NOT NULL")}
    classes: dict[str, list[str]] = {}
    for s, c in conn.execute("SELECT series_key, class_id FROM tickers WHERE series_key IS NOT NULL AND class_id IS NOT NULL"):
        classes.setdefault(s, [])
        if c not in classes[s]:
            classes[s].append(c)
    skipped = 0
    for ticker, entry in taxmix.items():
        s = series.get(ticker)
        if s is None or s not in classes:
            skipped += 1
            continue
        mix = {k: entry[k] for k in MIX_FIELDS if k in entry}
        for cid in classes[s]:
            out.setdefault(cid, {})["mix"] = dict(mix)
    for cid, y, asof in conn.execute("SELECT class_id, ttm_yield, asof FROM yields WHERE ttm_yield IS NOT NULL"):
        out.setdefault(cid, {}).update({"yld": y, "yld_asof": asof})
    last_skipped = skipped
    if skipped:
        log.warning("tax mix: %d ticker(s) not found in tickers, skipped", skipped)
    return out


def yields_refresh(conn, api_key: str | None, max_requests: int = 25, today: date | None = None) -> int:
    """Refresh trailing yields for taxmix tickers, stalest first, within a request budget. Returns yields stored."""
    if not api_key:
        return 0
    today = today or date.today()
    fresh_after = (today - timedelta(days=FRESH_DAYS)).isoformat()
    cls = _class_of_ticker(conn)
    asof = {c: a for c, a in conn.execute("SELECT class_id, asof FROM yields")}
    due = []
    for t in load_taxmix():
        c = cls.get(t)
        if c is None:
            continue
        a = asof.get(c) or ""
        if a and a >= fresh_after:
            continue
        due.append((a, t, c))
    due.sort()
    start = (today - timedelta(days=FETCH_DAYS)).isoformat()
    headers = {"Authorization": f"Token {api_key}"}
    stored = requests = 0
    for _, t, c in due:
        if requests >= max_requests:
            break
        requests += 1
        try:
            rows = net.get_json(f"https://api.tiingo.com/tiingo/daily/{t}/prices?startDate={start}", headers=headers)
            y = ttm_yield(rows)
        except (net.FetchError, ValueError, TypeError):
            log.warning("yield fetch failed for %s", t)
            continue
        if y is None:
            continue
        with store.transaction(conn):
            conn.execute("INSERT OR REPLACE INTO yields(class_id, ticker, ttm_yield, asof) VALUES(?,?,?,?)",
                         (c, t, y, today.isoformat()))
        stored += 1
    log.info("yields: %d requests, %d stored", requests, stored)
    return stored
