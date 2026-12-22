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
PAYOUT_WINDOW_DAYS = 350
STALE_PAYOUT_DAYS = 380
FETCH_DAYS = 400
FRESH_DAYS = 30
YIELD_METHOD = 2   # how ttm_yield counts (1: 365 days back from the last price); bump it to re-check every stored yield

last_skipped = 0   # taxmix tickers that doc() could not place (not in `tickers`), from the latest doc() call


def load_taxmix() -> dict:
    return json.loads(TAXMIX_PATH.read_text(encoding="utf-8")).get("funds", {})


def _day(row: dict) -> date:
    return date.fromisoformat(str(row["date"])[:10])


def ttm_yield(rows: list[dict]) -> float | None:
    """One year of dividends up to the latest payout, divided by the last close.

    The window is anchored at the latest payout, not the latest price: year-end payout dates move by a few days,
    so 365 days back from a mid-December price can hold two Decembers. It is shorter than a year so last year's
    payout stays out. A latest payout more than STALE_PAYOUT_DAYS old means the yield is zero.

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
    payouts = [(_day(r), r["divCash"]) for r in rows if (r.get("divCash") or 0) > 0]
    if not payouts or (last - payouts[-1][0]).days > STALE_PAYOUT_DAYS:
        return 0.0
    cutoff = payouts[-1][0] - timedelta(days=PAYOUT_WINDOW_DAYS)
    paid = sum(amount for day, amount in payouts if day > cutoff)
    return paid / close


def tcr_rows(conn) -> dict[str, dict]:
    out: dict[str, dict] = {}
    total = left_out = 0
    q = "SELECT class_id, years, before_tax, after_dist, filed FROM returns ORDER BY class_id, years"
    for cid, years, before, after, filed in conn.execute(q):
        if years not in PERIODS or before is None or after is None:
            continue
        total += 1
        t = fees.tcr(before, after)
        if t is None:  # unknown is an absent key, never zero
            left_out += 1
            continue
        e = out.setdefault(cid, {"tcr": {}, "d": None})
        e["tcr"][str(years)] = t
        if filed and (e["d"] is None or filed > e["d"]):
            e["d"] = filed
    if left_out:
        log.info("tax cost ratio: %s of %s pairs left out (impossible or implausible)", f"{left_out:,}", f"{total:,}")
    return out


def _class_of_ticker(conn) -> dict[str, str]:
    return {t: c for t, c in conn.execute("SELECT ticker, class_id FROM tickers WHERE class_id IS NOT NULL")}


def _sibling_yields(conn, out: dict, taxmix: dict, series: dict, classes: dict, measured: dict) -> None:
    """Give the other classes of a fund the yield measured on its taxmix ticker, moved by the expense-ratio difference.

    A class with its own measured yield keeps it. With either net expense ratio unknown, nothing is copied.
    """
    er = {c: n for c, n in conn.execute("SELECT class_id, net FROM fees WHERE net IS NOT NULL")}
    cls = _class_of_ticker(conn)
    for ticker in taxmix:
        base, s = cls.get(ticker), series.get(ticker)
        if base not in measured or base not in er or s not in classes:
            continue
        y, asof = measured[base]
        for cid in classes[s]:
            if cid in er and "yld" not in out.get(cid, {}):
                adjusted = max(0.0, round(y + er[base] - er[cid], 6))
                out.setdefault(cid, {}).update({"yld": adjusted, "yld_asof": asof, "yfrom": base})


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
    measured = {c: (y, asof) for c, y, asof in conn.execute(
        "SELECT class_id, ttm_yield, asof FROM yields WHERE ttm_yield IS NOT NULL")}
    for cid, (y, asof) in measured.items():
        out.setdefault(cid, {}).update({"yld": y, "yld_asof": asof})
    _sibling_yields(conn, out, taxmix, series, classes, measured)
    last_skipped = skipped
    if skipped:
        log.warning("tax mix: %d ticker(s) not found in tickers, skipped", skipped)
    return out


STALE_PRICE_DAYS = 10


def yields_refresh(conn, api_key: str | None, max_requests: int = 25, today: date | None = None) -> int:
    """Refresh trailing yields for taxmix tickers, least recently checked first, within a request budget.

    A ticker is due when its check is older than FRESH_DAYS or its yield was not counted by YIELD_METHOD. The
    latter go first, once: after a failed try under the current method they queue by check date like the rest,
    so they cannot starve the others. The old yield is kept, and published, until a recompute succeeds.

    Each counted call is exactly one HTTP request (attempts=1); a 429 ends the run. A failed or unusable
    check updates `checked` only, so a permanently failing ticker cannot starve the others and an earlier
    good yield (and its `asof`) is kept. Returns the number of yields stored.
    """
    if not api_key:
        return 0
    today = today or date.today()
    fresh_after = (today - timedelta(days=FRESH_DAYS)).isoformat()
    stale_before = today - timedelta(days=STALE_PRICE_DAYS)
    cls = _class_of_ticker(conn)
    stored_rows = {c: (a, m) for c, a, m in conn.execute("SELECT class_id, checked, method FROM yields")}
    since = _method_since(conn, today)
    due, seen = [], set()
    for t in load_taxmix():
        c = cls.get(t)
        if c is None or c in seen:
            continue
        seen.add(c)
        a, method = stored_rows.get(c, (None, None))
        a = a or ""
        outdated = method != YIELD_METHOD
        if a and a >= fresh_after and not outdated:
            continue
        untried = outdated and a < since
        due.append((not untried, a, t, c))
    due.sort()
    start = (today - timedelta(days=FETCH_DAYS)).isoformat()
    headers = {"Authorization": f"Token {api_key}"}
    stored = requests = 0
    for _, _, t, c in due:
        if requests >= max_requests:
            break
        requests += 1
        y = last = None
        try:
            rows = net.get_json(f"https://api.tiingo.com/tiingo/daily/{t}/prices?startDate={start}",
                                headers=headers, attempts=1)
            y = ttm_yield(rows)
            last = max(_day(r) for r in rows) if y is not None else None
        except net.FetchError as e:
            log.warning("yield fetch failed for %s (status %s)", t, e.status)
            if e.status == 429:
                _mark_checked(conn, c, t, today)
                break
        except (ValueError, TypeError, KeyError):
            log.warning("yield data unusable for %s", t)
        if y is None or last is None or last < stale_before:
            _mark_checked(conn, c, t, today)
            continue
        with store.transaction(conn):
            conn.execute("INSERT OR REPLACE INTO yields(class_id, ticker, ttm_yield, asof, checked, method) "
                         "VALUES(?,?,?,?,?,?)", (c, t, y, last.isoformat(), today.isoformat(), YIELD_METHOD))
        stored += 1
    log.info("yields: %d requests, %d stored", requests, stored)
    return stored


def _method_since(conn, today: date) -> str:
    """The day YIELD_METHOD first ran on this database (recorded on that run)."""
    method, _, day = (store.get_meta(conn, "yield_method_since") or "").partition(":")
    if method != str(YIELD_METHOD):
        day = today.isoformat()
        with store.transaction(conn):
            store.set_meta(conn, "yield_method_since", f"{YIELD_METHOD}:{day}")
    return day


def _mark_checked(conn, class_id: str, ticker: str, today: date) -> None:
    with store.transaction(conn):
        conn.execute("INSERT INTO yields(class_id, ticker, checked) VALUES(?,?,?) "
                     "ON CONFLICT(class_id) DO UPDATE SET checked = excluded.checked", (class_id, ticker, today.isoformat()))
