"""Size and style: A.A.I.'s own 3x3 grid, from free SEC data.

Size comes from where a stock sits in its market's cumulative weight (largest names
first). Style compares each stock with the others of its size band on five value
measures and four growth measures taken from its last annual report (10-K), then
splits the band into thirds by number of companies. Nothing here is a third party's
rating or score.

Unknown is never zero: a factor with a missing or unusable input is None, and a
stock without enough factors gets no style.
"""
from __future__ import annotations

import datetime as dt
import json
import zipfile
from pathlib import Path

from pipeline import identify, net, rollup, store

COMPANYFACTS_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"

PREDECESSORS_PATH = Path(__file__).resolve().parent.parent / "data" / "cik_predecessors.json"

LARGE_CUT, MID_CUT = 0.70, 0.90
VALUE_FACTORS = ("ep", "bp", "sp", "cfp", "dp")
GROWTH_FACTORS = ("g_eps", "g_rev", "g_cf", "g_bv")
MIN_VALUE, MIN_GROWTH = 3, 2
UNSTYLED_SHOWN = 25            # large and mid US names with no style that refresh reports, largest first

FLOW_DAYS = (350, 380)        # an annual flow fact spans about a year
GROWTH_YEARS = 3
FY_MATCH_DAYS = 45            # FY-3 is the annual period ending within this of 3 years earlier
STALE_DAYS = 400              # a series whose newest year trails the others by more than this is ignored
WARN_AFTER_DAYS = 7          # a style month that has waited longer than this prints a warning
MIN_CIK_SHARE = 0.90          # the month waits until this share of VTI's long weight has a CIK
STYLE_KEYS = "3"              # bump whenever the keying of positions or the method changes, so this month's grid is redone

EPS_TAGS = ("EarningsPerShareDiluted", "EarningsPerShareBasic")
REVENUE_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet")
EQUITY_TAGS = ("StockholdersEquity",)
OCF_TAGS = ("NetCashProvidedByUsedInOperatingActivities",)
DPS_TAGS = ("CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid")
SHARES_FALLBACK_TAGS = ("WeightedAverageNumberOfDilutedSharesOutstanding",)


def size_bands(weights: dict[str, float]) -> dict[str, str]:
    """L / M / S by the cumulative share of total weight *before* each name, largest first."""
    pos = {k: w for k, w in weights.items() if w and w > 0}
    total = sum(pos.values())
    out: dict[str, str] = {}
    before = 0.0
    for key in sorted(pos, key=lambda k: (-pos[k], k)):
        share = before / total
        out[key] = "L" if share < LARGE_CUT else "M" if share < MID_CUT else "S"
        before += pos[key]
    return out


# ---- annual facts -----------------------------------------------------------

def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _annual(facts: dict, ns: str, tags: tuple[str, ...], *, instant: bool = False) -> dict[str, float]:
    """{period end: value} of one concept's annual 10-K facts.

    Only form 10-K / fp FY. A flow fact must span about a year (a 10-K also carries quarters
    and prior years under the same fiscal-year label); an instant has no start. A restated
    period keeps the latest `filed`. Of the candidate tags, the one with the newest year wins
    (companies change tags over time), the listed order breaking ties.
    """
    best: dict[str, float] = {}
    best_end = ""
    for tag in tags:
        node = (facts.get("facts") or {}).get(ns, {}).get(tag)
        if not node:
            continue
        found: dict[str, tuple[str, float]] = {}
        for rows in (node.get("units") or {}).values():
            for r in rows:
                if r.get("form") != "10-K" or r.get("fp") != "FY" or r.get("val") is None or not r.get("end"):
                    continue
                if instant:
                    if r.get("start"):
                        continue
                else:
                    if not r.get("start"):
                        continue
                    try:
                        span = (_d(r["end"]) - _d(r["start"])).days
                    except ValueError:
                        continue
                    if not FLOW_DAYS[0] <= span <= FLOW_DAYS[1]:
                        continue
                filed = r.get("filed") or ""
                if r["end"] not in found or filed >= found[r["end"]][0]:
                    found[r["end"]] = (filed, r["val"])
        if found and max(found) > best_end:
            best_end = max(found)
            best = {e: v for e, (_, v) in found.items()}
    return best


def _cagr(series: dict[str, float], ref_end: str | None) -> float | None:
    """3-fiscal-year CAGR, latest year over FY-3. None if either end is missing or not positive."""
    if not series:
        return None
    latest = max(series)
    if ref_end and (_d(ref_end) - _d(latest)).days > STALE_DAYS:
        return None
    target = _d(latest) - dt.timedelta(days=round(365.25 * GROWTH_YEARS))
    base = [e for e in series if abs((_d(e) - target).days) <= FY_MATCH_DAYS]
    if not base:
        return None
    start = series[min(base, key=lambda e: abs((_d(e) - target).days))]
    end = series[latest]
    if start is None or end is None or start <= 0 or end <= 0:
        return None
    return (end / start) ** (1 / GROWTH_YEARS) - 1


def _latest(series: dict[str, float], ref_end: str | None) -> float | None:
    if not series:
        return None
    end = max(series)
    if ref_end and (_d(ref_end) - _d(end)).days > STALE_DAYS:
        return None
    return series[end]


def factor_table(facts: dict, price: float) -> dict[str, float | None]:
    """Value and growth factors from one companyfacts JSON (10-K, fiscal-year facts only)."""
    eps = _annual(facts, "us-gaap", EPS_TAGS)
    rev = _annual(facts, "us-gaap", REVENUE_TAGS)
    eq = _annual(facts, "us-gaap", EQUITY_TAGS, instant=True)
    ocf = _annual(facts, "us-gaap", OCF_TAGS)
    dps = _annual(facts, "us-gaap", DPS_TAGS)
    ends = [max(s) for s in (eps, rev, eq, ocf) if s]
    ref = max(ends) if ends else None

    shares = None
    cover = _annual_dei_shares(facts)
    if cover is not None:
        shares = cover
    else:
        shares = _latest(_annual(facts, "us-gaap", SHARES_FALLBACK_TAGS), ref)
    if shares is not None and shares <= 0:
        shares = None
    p = price if price and price > 0 else None

    def per_price(v: float | None) -> float | None:
        return v / p if v is not None and p else None

    def per_share_price(v: float | None) -> float | None:
        return v / shares / p if v is not None and shares and p else None

    return {
        "ep": per_price(_latest(eps, ref)),
        "bp": per_share_price(_latest(eq, ref)),
        "sp": per_share_price(_latest(rev, ref)),
        "cfp": per_share_price(_latest(ocf, ref)),
        "dp": per_price(_latest(dps, ref)),
        "g_eps": _cagr(eps, ref),
        "g_rev": _cagr(rev, ref),
        "g_cf": _cagr(ocf, ref),
        "g_bv": _cagr(eq, ref),
    }


def _annual_dei_shares(facts: dict) -> float | None:
    """The newest cover-page share count from a 10-K (dei), or None."""
    node = ((facts.get("facts") or {}).get("dei") or {}).get("EntityCommonStockSharesOutstanding")
    best: tuple[str, float] | None = None
    for rows in ((node or {}).get("units") or {}).values():
        for r in rows:
            if r.get("form") == "10-K" and r.get("fp") == "FY" and r.get("val") and r.get("end"):
                key = (r["end"], r.get("filed") or "", r["val"])  # a tie takes the largest value (dual-class issuers)
                if best is None or key >= best[0]:
                    best = (key, r["val"])  # type: ignore[assignment]
    return best[1] if best and best[1] > 0 else None


def merge_facts(new: dict, old: dict) -> dict:
    """One companyfacts JSON out of a filer's and its predecessor's: the unit rows joined tag by tag.

    The predecessor's rows come first, so where both report a period with the same filing date the new filer's us-gaap annual
    figure wins. The dei share count is different: there the larger value wins, whichever filer it came from.
    """
    merged: dict[str, dict] = {}
    for ns in ("us-gaap", "dei"):
        tags: dict[str, dict] = {}
        for facts in (old, new):
            for tag, node in ((facts.get("facts") or {}).get(ns) or {}).items():
                units = tags.setdefault(tag, {"units": {}})["units"]
                for unit, rows in (node.get("units") or {}).items():
                    units[unit] = units.get(unit, []) + rows
        merged[ns] = tags
    return {"facts": merged}


def _member(z: zipfile.ZipFile, names: set[str], cik: str) -> dict | None:
    """One company's facts from the bulk zip, or None where it is absent or unreadable."""
    member = f"CIK{cik.zfill(10)}.json"
    if member not in names:
        return None
    try:
        return json.loads(z.read(member))
    except ValueError:
        return None


# ---- style ------------------------------------------------------------------

def _percentiles(values: dict[str, float]) -> dict[str, float]:
    """(rank - 1) / (count - 1), ties averaged; one member gives 0.5."""
    n = len(values)
    if n == 1:
        return {k: 0.5 for k in values}
    order = sorted(values, key=lambda k: values[k])
    out: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = (i + j) / 2 + 1
        for k in order[i:j + 1]:
            out[k] = (avg_rank - 1) / (n - 1)
        i = j + 1
    return out


def styles(table: dict[str, dict], bands: dict[str, str]) -> dict[str, str]:
    """V / B / G per name: thirds, by number of names, of each band sorted by (growth percentile - value percentile)."""
    out: dict[str, str] = {}
    for band in sorted(set(bands.values())):
        members = [k for k, b in bands.items() if b == band and k in table]
        pct: dict[str, dict[str, float]] = {}
        for f in VALUE_FACTORS + GROWTH_FACTORS:
            have = {k: table[k][f] for k in members if table[k].get(f) is not None}
            for k, v in _percentiles(have).items():
                pct.setdefault(k, {})[f] = v
        net_score: dict[str, float] = {}
        for k in members:
            v = [pct.get(k, {})[f] for f in VALUE_FACTORS if f in pct.get(k, {})]
            g = [pct.get(k, {})[f] for f in GROWTH_FACTORS if f in pct.get(k, {})]
            if len(v) >= MIN_VALUE and len(g) >= MIN_GROWTH:
                net_score[k] = sum(g) / len(g) - sum(v) / len(v)
        # thirds are counted in scored names, not weight: each name's place is the middle of its own slot
        n = len(net_score)
        for i, k in enumerate(sorted(net_score, key=lambda k: (net_score[k], k))):
            place = (i + 0.5) / n
            out[k] = "V" if place < 1 / 3 else "B" if place < 2 / 3 else "G"
    return out


# ---- monthly refresh --------------------------------------------------------

def _series_key(conn, ticker: str) -> str | None:
    row = conn.execute("SELECT series_key FROM tickers WHERE ticker = ?", (ticker,)).fetchone()
    return row[0] if row and row[0] else None


def _universe(conn, series_key: str) -> tuple[dict[str, float], dict[str, float]]:
    """(weights, prices) by issuer key for one fund's common-stock positions.

    Keyed as `rollup` and the securities table key the same positions (`identify.position_key`), so a position filed with
    no LEI, or a stray one, is sized under the key it is published under and finds that row's CIK.
    """
    idmap = {r[0]: {"figi": r[1], "ticker": r[2], "name": r[3]}
             for r in conn.execute("SELECT id, figi, ticker, name FROM idmap")}
    figi_lei = rollup._Ctx(conn).figi_lei
    cols = ("n", "name", "title", "lei", "cusip", "isin", "ticker", "pct", "value_usd", "balance", "unit", "asset_cat")
    weights: dict[str, float] = {}
    prices: dict[str, tuple[float, float]] = {}
    for row in conn.execute(f"SELECT series_key, {', '.join(cols)} FROM positions WHERE series_key = ?", (series_key,)):
        pos = dict(zip(("series_key",) + cols, row))
        if not pos["pct"] or pos["pct"] <= 0 or pos["asset_cat"] not in ("EC", "EP"):
            continue
        ident = pos["isin"] or pos["cusip"]
        idrow = idmap.get(ident)
        try:
            key = identify.position_key(pos, idrow, figi_lei)
        except ValueError:
            continue
        weights[key] = weights.get(key, 0.0) + pos["pct"]
        v, b = pos["value_usd"], pos["balance"]
        if pos["unit"] == "NS" and b and b > 0 and v and v > 0 and v > prices.get(key, (0.0, 0.0))[0]:
            prices[key] = (v, v / b)
    return weights, {k: p for k, (_, p) in prices.items()}


def _waiting(conn, today: dt.date, reason: str) -> dict:
    """A deferred month: remember the first day it waited, and say so once it has waited more than a week."""
    since = store.get_meta(conn, "style_waiting_since")
    if not since:
        since = today.isoformat()
        store.set_meta(conn, "style_waiting_since", since)
    if (today - dt.date.fromisoformat(since)).days > WARN_AFTER_DAYS and not store.get_meta(conn, "style_warned"):
        print(f"::warning::style: waiting since {since}: {reason}", flush=True)
        store.set_meta(conn, "style_warned", "1")
    return {"ok": True, "waiting": reason}


def refresh(conn, *, tmp_dir=None, today: dt.date | None = None) -> dict:
    """Once a month: size for every stock in VTI / VXUS, style where a 10-K gives factors."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    month = today.strftime("%Y-%m")
    if store.get_meta(conn, "style_keys") != STYLE_KEYS:      # positions are keyed differently: redo this month once
        with store.transaction(conn):
            store.delete_meta(conn, "style_month")
            store.set_meta(conn, "style_keys", STYLE_KEYS)
    if store.get_meta(conn, "style_month") == month:
        return {"skipped": True, "month": month}
    us_series, xus_series = _series_key(conn, "VTI"), _series_key(conn, "VXUS")
    if not us_series or not xus_series:
        return {"ok": False, "reason": "VTI or VXUS has no series"}
    us_w, us_price = _universe(conn, us_series)
    xus_w, _ = _universe(conn, xus_series)
    if not us_w or not xus_w:
        return {"ok": False, "reason": "VTI or VXUS has no positions"}
    # no CIK without a ticker, and no ticker until OpenFIGI has mapped the identifier: a month locked in now stays blank.
    # Only what VTI and VXUS hold counts; an identifier OpenFIGI will not answer elsewhere in the library cannot hold the grid back.
    backlog = len(identify.pending(conn, 10**6, priority_only=True))
    if backlog:
        return _waiting(conn, today, f"OpenFIGI still has {backlog} identifiers held by VTI or VXUS to map")
    us_band, xus_band = size_bands(us_w), size_bands(xus_w)

    cik = {k: c for k, c in conn.execute("SELECT key, cik FROM securities WHERE cik IS NOT NULL AND cik != ''")}
    covered = sum(w for k, w in us_w.items() if k in cik) / sum(us_w.values())
    if covered < MIN_CIK_SHARE:
        return _waiting(conn, today, f"only {covered:.0%} of VTI's weight has a CIK so far (need {MIN_CIK_SHARE:.0%})")
    need = {k: str(cik[k]).zfill(10) for k in us_band if k in cik and k in us_price}
    predecessors = json.loads(PREDECESSORS_PATH.read_text(encoding="utf-8"))["ciks"]
    table: dict[str, dict] = {}
    if need:
        tmp = Path(tmp_dir) if tmp_dir else Path("state/tmp")
        tmp.mkdir(parents=True, exist_ok=True)
        zpath = tmp / "companyfacts.zip"
        try:
            net.download(COMPANYFACTS_URL, zpath)
            with zipfile.ZipFile(zpath) as z:
                names = set(z.namelist())
                for key, c in need.items():
                    facts = _member(z, names, c)
                    earlier = predecessors.get(c.lstrip("0"))
                    old = _member(z, names, earlier) if earlier else None
                    if old is not None:
                        facts = merge_facts(facts or {}, old)
                    if facts is not None:
                        table[key] = factor_table(facts, us_price[key])
        finally:
            zpath.unlink(missing_ok=True)

    us_style = styles(table, us_band)
    sizes = dict(xus_band)
    sizes.update(us_band)                     # a name in both markets takes its US band
    grid_style = dict(us_style)
    placed = [k for (k,) in conn.execute("SELECT key FROM securities") if k in sizes]
    with store.transaction(conn):
        conn.execute("UPDATE securities SET size = NULL, style = NULL")   # nothing keeps a stale grid position
        conn.executemany("UPDATE securities SET size = ?, style = ? WHERE key = ?",
                         [(sizes[k], grid_style.get(k), k) for k in placed])
        store.set_meta(conn, "style_month", month)
        store.set_meta(conn, "style_waiting_since", "")
        store.set_meta(conn, "style_warned", "")
    tickers = dict(conn.execute("SELECT key, ticker FROM securities"))
    missed = sorted((k for k, b in us_band.items() if b in ("L", "M") and k not in us_style), key=lambda k: (-us_w[k], k))
    unstyled = [[tickers.get(k), cik.get(k), *(sum(table.get(k, {}).get(f) is not None for f in fs)
                                              for fs in (VALUE_FACTORS, GROWTH_FACTORS))] for k in missed[:UNSTYLED_SHOWN]]
    return {"ok": True, "us_names": len(us_band), "non_us_names": len(xus_band),
            "sized": len(placed), "styled": sum(1 for k in placed if k in grid_style), "unstyled": unstyled}
