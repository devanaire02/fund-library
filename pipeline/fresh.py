"""Fresher ETF layer: TickerInside republishes many ETFs' daily issuer holdings files.

`refresh` fetches one file per ETF series (politely: tickerinside.com is throttled to 4 a second
in `net`, and a run stops at 5,000 requests), `check` decides whether a file may replace the
SEC N-PORT holdings, and `rollup.build_fund` uses an accepted file in place of the SEC positions,
keeping the SEC version's date, source and link in `alt`.

TickerInside lists stock lines only, as percent of the fund. Everything here works in fractions.
Cash is not listed: the rollup's cash remainder (1 - sum of weights) covers it.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from datetime import date, datetime

from pipeline import identify, net, rollup, store

log = logging.getLogger(__name__)

API = "https://tickerinside.com/api/v1/fund/{ticker}.json"
MAX_REQUESTS = 5000
MAX_FAILURES_IN_A_ROW = 20   # a dead host: stop instead of spending the whole request cap
RETRY_404_DAYS = 7    # a series TickerInside has no file for is not asked again until this many days after the check
MAX_AGE_DAYS = 10     # holdings_as_of may be this many days before today ...
MAX_AHEAD_DAYS = 5    # ... or this many after it (issuers date a file with the next business day)
SUM_RANGE = (0.90, 1.10)
COUNT_RANGE = (0.5, 2.0)
MAX_UNMATCHED = 0.05  # of the file's stock weight: a line matching no company has no sector, size or key to overlap on
LONG_SKIP = 1.10      # rule 4 is skipped when the SEC version's long total is above this
LEVERAGED = re.compile(r"\b(2X|3X|INVERSE|ULTRA(?![- ]?SHORT))", re.I)
KEEP = ("ticker", "name", "page_url", "cite_as", "license", "identifiers", "source_layer", "as_of", "holdings_as_of",
        "positions", "holdings", "expense_ratio", "expense_ratio_gross", "expense_ratio_as_of", "expense_ratio_filing_url")


def _date(s) -> date | None:
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _weights(ti: dict) -> list[float]:
    """Holdings weights as fractions (TickerInside gives percent). Entries that are not numbers are left out."""
    out = []
    for v in (ti.get("holdings") or {}).values():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(v / 100)
    return out


def ti_count(ti: dict) -> int:
    n = ti.get("positions")
    return n if isinstance(n, int) and not isinstance(n, bool) else len(ti.get("holdings") or {})


def sec_count(sec_doc: dict) -> int:
    n = sec_doc.get("n_stock")
    if n is not None:
        return n
    return sum(1 for p in sec_doc.get("pos") or [] if p.get("a") == "stock")


def check(ti: dict, sec_doc: dict | None, today: date) -> tuple[bool, str]:
    """May this TickerInside file replace the SEC holdings? `(True, "ok")` or `(False, reason)`."""
    if ti.get("source_layer") != "issuer":
        return False, f"source layer is {ti.get('source_layer')!r}, not 'issuer'"
    asof = _date(ti.get("holdings_as_of"))
    if asof is None:
        return False, "no holdings date"
    days_old = (today - asof).days
    if days_old > MAX_AGE_DAYS:
        return False, f"holdings dated {asof}, {days_old} days old"
    if days_old < -MAX_AHEAD_DAYS:
        return False, f"holdings dated {asof}, {-days_old} days in the future"
    if sec_doc is not None:
        sec_asof = _date(sec_doc.get("asof"))
        if sec_asof is not None and asof <= sec_asof:
            return False, f"holdings dated {asof} are not later than the SEC version ({sec_asof})"
    skip_sum = bool(LEVERAGED.search(str(ti.get("name") or "")))
    if sec_doc is not None:
        long_total = sum(((sec_doc.get("x") or {}).get("alloc") or {}).get("long", {}).values())
        skip_sum = skip_sum or long_total > LONG_SKIP
    if not skip_sum:
        total = sum(_weights(ti))
        if not SUM_RANGE[0] <= total <= SUM_RANGE[1]:
            return False, f"weights sum to {total:.3f}"
    if sec_doc is not None:
        mine, theirs = ti_count(ti), sec_count(sec_doc)
        if not theirs * COUNT_RANGE[0] <= mine <= theirs * COUNT_RANGE[1]:
            return False, f"{mine} positions against {theirs} in the SEC version"
    return True, "ok"


def usable(ti: dict, fund: dict | None, today: date) -> bool:
    """Build-time guard on an accepted file: later than the SEC report date, and inside the rule-2 window of today."""
    asof = _date(ti.get("holdings_as_of"))
    if asof is None:
        return False
    if fund is not None and fund.get("report_date") and asof <= (_date(fund["report_date"]) or date.min):
        return False
    return -MAX_AHEAD_DAYS <= (today - asof).days <= MAX_AGE_DAYS


def matched_enough(positions: list[dict]) -> bool:
    """Build-time guard for a fund with an SEC filing: may `to_positions`' lines stand in for it? At most MAX_UNMATCHED
    of their positive weight may be in lines that match no company."""
    held = [p for p in positions if p["pct"] > 0]
    return sum(p["pct"] for p in held if p["unmatched"]) <= MAX_UNMATCHED * sum(p["pct"] for p in held) + 1e-12


def _norm(ticker: str | None) -> str:
    return rollup.norm_ticker(ticker)


def _choose(cands: list[tuple]) -> str | None:
    """The company a ticker line means, from (key, lei, registrants) candidates.

    The key with the most registrants wins when it holds two thirds of the ticker's registrants (`identify.MAJORITY`;
    a registrant counts once however many of its series hold the listing). Short of
    that, as before: of several keys, the ones with an LEI; then the one left, if only one is."""
    if not cands:
        return None
    counts: dict[str, int] = {}
    for key, _, n in cands:
        counts[key] = counts.get(key, 0) + n
    top = identify.majority(counts)
    if top:
        return top
    keys = list(counts)
    if len(keys) > 1:
        keys = list(dict.fromkeys(c[0] for c in cands if c[1])) or keys
    return keys[0] if len(keys) == 1 else None


def _resolve(index: "rollup.Tickers", key: str) -> tuple[str | None, str | None]:
    """(securities key or None, country code from a `CODE.XX` key or None).

    A plain line is a US listing. A `CODE.XX` line that no US ticker matches is CODE on market XX (ISO country code)."""
    nk = _norm(key)
    if nk.endswith(".PFD"):
        nk = nk[: -len(".PFD")]
    cands = index.plain(nk)
    country = None
    m = re.fullmatch(r"(.+)\.([A-Z]{2})", nk)
    if m and not cands:
        code, country = m.groups()
        cands = index.abroad(code, country)
    return _choose(cands), country


def _holdings(ti: dict):
    """(n, ticker line, weight in percent) for each holding with a numeric weight."""
    for n, (key, w) in enumerate((ti.get("holdings") or {}).items(), start=1):
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            yield n, key, w


def to_positions(ti: dict, conn, _ctx=None) -> list[dict]:
    """Each holding as a position `rollup` can consume (weights as fractions in `pct`)."""
    ctx = _ctx or rollup._Ctx(conn)
    index = ctx.sec_by_ticker
    series = (ti.get("identifiers") or {}).get("series_id") or ""
    out = []
    for n, key, w in _holdings(ti):
        pfd = key.upper().endswith(".PFD")
        sec_key, country = _resolve(index, key)
        out.append({"series_key": series, "n": n, "name": None, "title": None, "lei": None, "cusip": None, "isin": None,
                    "ticker": key.upper(), "pct": w / 100, "asset_cat": "EP" if pfd else "EC", "issuer_cat": "CORP",
                    "country": country, "deriv_cat": None, "m_figi": None, "m_ticker": None, "m_name": None,
                    "key": sec_key or f"T:{key}", "unmatched": sec_key is None})
    return out


def unmatched(conn, _ctx=None) -> tuple[int, int, float, float]:
    """(lines unmatched, lines, unmatched weight, weight) over every accepted TickerInside file; weights as fractions."""
    ctx = _ctx or rollup._Ctx(conn)
    index = ctx.sec_by_ticker
    lines = missed = 0
    weight = missed_w = 0.0
    for (payload,) in conn.execute("SELECT payload FROM fresh WHERE accepted = 1 AND payload IS NOT NULL ORDER BY series_key"):
        try:
            ti = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(ti, dict):
            continue
        for _, key, w in _holdings(ti):
            lines += 1
            weight += w / 100
            if _resolve(index, key)[0] is None:
                missed += 1
                missed_w += w / 100
    return missed, lines, missed_w, weight


def log_unmatched(conn, _ctx=None) -> None:
    missed, lines, missed_w, weight = unmatched(conn, _ctx)
    share = f"{missed_w / weight:.1%} of weight" if weight > 0 else "weight unknown"
    log.info("fresh: %s of %s lines unmatched (%s)", f"{missed:,}", f"{lines:,}", share)


def log_kept_sec(etfs: int) -> None:
    log.info("fresh: %s ETFs kept their SEC filing (more than %s of the fresh file's stock weight matched no company)",
             f"{etfs:,}", f"{MAX_UNMATCHED:.0%}")


def _trim(ti: dict) -> dict:
    out = {k: ti[k] for k in KEEP if k in ti}
    if "identifiers" in out:
        out["identifiers"] = {k: v for k, v in (out["identifiers"] or {}).items() if k in ("series_id", "class_id")}
    return out


def _fee_pct(v) -> float | None:
    return round(v / 100, 8) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _store_fees(conn, ti: dict, ticker: str) -> None:
    row = conn.execute("SELECT class_id FROM tickers WHERE ticker = ?", (ticker,)).fetchone()
    class_id = (row[0] if row else None) or (ti.get("identifiers") or {}).get("class_id")
    net_fee, gross = _fee_pct(ti.get("expense_ratio")), _fee_pct(ti.get("expense_ratio_gross"))
    if not class_id or (net_fee is None and gross is None):
        return
    conn.execute("INSERT OR IGNORE INTO fees(class_id, gross, net, filed, url, src) VALUES (?,?,?,?,?,?)",
                 (class_id, gross, net_fee, ti.get("expense_ratio_as_of"), ti.get("expense_ratio_filing_url"), "tickerinside"))


def _note(conn, series: str, today: date, url: str, reason: str) -> None:
    """A failed fetch (not a 404): record when and why, keep any accepted file and its payload."""
    cur = conn.execute("UPDATE fresh SET checked = ?, reason = ? WHERE series_key = ?", (today.isoformat(), reason, series))
    if not cur.rowcount:
        _save(conn, series, today, url=url, reason=reason)


def _save(conn, series: str, today: date, *, asof=None, url=None, n=None, payload=None, accepted=False, reason: str) -> None:
    conn.execute("INSERT OR REPLACE INTO fresh(series_key, asof, url, n, payload, checked, accepted, reason) VALUES (?,?,?,?,?,?,?,?)",
                 (series, asof, url, n, payload, today.isoformat(), 1 if accepted else 0, reason))


def refresh(conn, budget_s: int = 1800, today: date | None = None) -> dict:
    """Fetch one TickerInside file per ETF series and store the verdict. Returns `{"fetched", "accepted"}`."""
    today = today or date.today()
    ctx = rollup._Ctx(conn)
    todo = conn.execute("SELECT t.series_key, MIN(t.ticker) FROM tickers t LEFT JOIN fresh f ON f.series_key = t.series_key "
                        "WHERE t.kind = 'etf' AND t.series_key IS NOT NULL GROUP BY t.series_key "
                        "ORDER BY MAX(f.checked) IS NOT NULL, MAX(f.checked), t.series_key").fetchall()
    missing = {s: c for s, c in conn.execute("SELECT series_key, checked FROM fresh WHERE reason = '404'")}
    start = time.monotonic()
    fetched = accepted = 0
    stopped = None
    failures = 0
    for series, ticker in todo:
        if fetched >= MAX_REQUESTS or time.monotonic() - start >= budget_s:
            break
        checked = _date(missing.get(series))
        if checked is not None and (today - checked).days < RETRY_404_DAYS:
            continue
        url = API.format(ticker=urllib.parse.quote(ticker.lower(), safe="."))
        fetched += 1
        try:
            ti = net.get_json(url, attempts=1)      # one try each: a miss waits for tomorrow instead of hammering a throttled host
        except net.FetchError as e:
            with store.transaction(conn):
                if e.status == 404:
                    _save(conn, series, today, url=url, reason="404")
                else:
                    _note(conn, series, today, url, f"fetch failed: {e.status}" if e.status is not None else "fetch failed")
            if e.status == 429:
                stopped = "rate limited (429)"
                break
            failures = 0 if e.status == 404 else failures + 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                stopped = f"{failures} fetches in a row failed"
                break
            continue
        except Exception as e:  # a bad body or a dropped connection must not stop the run
            log.warning("TickerInside %s: %s", ticker, e)
            with store.transaction(conn):
                _note(conn, series, today, url, f"error: {type(e).__name__}")
            failures += 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                stopped = f"{failures} fetches in a row failed"
                break
            continue
        failures = 0
        if not isinstance(ti, dict):
            with store.transaction(conn):
                _note(conn, series, today, url, "not a fund file")
            continue
        sec_doc = None
        if series in ctx.funds:
            try:
                sec_doc = rollup.build_fund(conn, series, ctx, use_fresh=False)
                sec_doc["n_stock"] = sum(1 for p in ctx.positions(series)
                                         if rollup.asset_type(p["asset_cat"], p["issuer_cat"], p["deriv_cat"]) == "stock")
            except Exception as e:
                log.exception("SEC version of %s could not be built", series)
                with store.transaction(conn):
                    _note(conn, series, today, url, f"sec build failed: {type(e).__name__}: {e}")
                continue
        ok, reason = check(ti, sec_doc, today)
        accepted += ok
        with store.transaction(conn):
            _save(conn, series, today, asof=ti.get("holdings_as_of"), url=ti.get("page_url") or url, n=ti_count(ti),
                  payload=json.dumps(_trim(ti)), accepted=ok, reason=reason)
            _store_fees(conn, ti, ticker)
    try:
        log_unmatched(conn, ctx)
    except Exception:  # a diagnostic count: it must never fail the fresh layer
        log.exception("fresh: the count of unmatched lines failed")
    out = {"fetched": fetched, "accepted": accepted}
    if stopped:
        out["stopped"] = stopped
    return out
