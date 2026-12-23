"""Fund rollup: a fund's stored holdings become one `h/{file}.json` document.

Funds held inside a fund are looked through (3 levels, no cycles), rows for the same
issuer and asset type are merged, long/short/net, sector, region, size-and-style and bond
mix are worked out from every row, and only then do tiny positions fold into `other`.
Weights are decimal fractions. Unknown is never zero: it goes to `not_classified`, and a
fund that cannot be looked through stays one `fund` row.

No CUSIP or ISIN ever reaches a document. An issuer key built from one is replaced by the
position's own `U:{series_key}:{n}`; a ticker that is one is dropped; one inside a name is taken out
(see idcheck). A fund is only skipped if one still slips through, which the scrub rules out.
"""
from __future__ import annotations

import json
import logging
import re
from collections import OrderedDict
from datetime import date
from typing import Iterator

from pipeline import classify, idcheck, identify, names

log = logging.getLogger(__name__)

MAX_DEPTH = 3
FOLD_BELOW = 0.0001
PARTIAL_DERIVATIVES = 0.05
PARTIAL_CASH = 0.25
PARTIAL_FRESH_CASH = 0.10
ALLOC_KEYS = ("cash", "us_stock", "intl_stock", "bond", "other", "not_classified")
REGIONS = ("north_america", "latin_america", "united_kingdom", "europe_developed", "europe_emerging",
           "africa_middle_east", "japan", "australasia", "asia_developed", "asia_emerging")
SIZE_STYLES = tuple(a + b for a in "LMS" for b in "VBG")
BOND_TYPES = ("treasury", "agency", "muni", "corporate", "foreign_gov", "securitized")
NC = "not_classified"
# Rows kept in memory between lookups. A fund's positions are read for its rows and again for its bond share, and the
# big index funds that funds of funds hold are read again for every fund of funds: both are served from here.
POSITIONS_CACHE_ROWS = 200_000
LEAF_CACHE_ROWS = 400_000      # finished rows of underlying funds that hold no fund themselves


def asset_type(asset_cat: str | None, issuer_cat: str | None, deriv_cat: str | None) -> str:
    ac, ic = (asset_cat or "").strip().upper(), (issuer_cat or "").strip().upper()
    if deriv_cat or (ac.startswith("D") and ac != "DBT"):
        return "derivative"
    if ac == "EC" and ic == "RF":
        return "fund"
    if ac in ("STIV", "RA"):
        return "cash"
    if ac == "EC":
        return "stock"
    if ac == "EP":
        return "other"
    if ac in ("DBT", "LON", "SN") or ac.startswith("ABS"):
        return "bond"
    return "other"


def bond_type(issuer_cat: str | None, asset_cat: str | None) -> str:
    ic, ac = (issuer_cat or "").strip().upper(), (asset_cat or "").strip().upper()
    if ac.startswith("ABS"):
        return "securitized"
    return {"UST": "treasury", "USGA": "agency", "USGSE": "agency", "MUN": "muni", "NUSS": "foreign_gov"}.get(ic, "corporate")


def _r(x: float) -> float:
    return round(x, 6) + 0.0  # + 0.0 turns -0.0 into 0.0


def norm_ticker(ticker: str | None) -> str:
    """A ticker as the fresh ETF layer compares it: "/" and spaces become dots, upper case."""
    return re.sub(r"[/\s]+", ".", (ticker or "").strip().upper())


class Tickers:
    """Every ticker a held company trades under, from `listings` (with how many positions carry each listing), and
    `securities.ticker` for a company with no listing row. Read once per context.

    A candidate is (securities key, lei or None, n): n is the registrants behind it, 0 when it came from securities alone.
    """

    def __init__(self, conn):
        listed = set()
        self._us: dict[str, list[tuple]] = {}         # plain lines: US listings
        self._unknown: dict[str, list[tuple]] = {}    # listings whose market is not known
        self._abroad: dict[tuple[str, str], list[tuple]] = {}   # (code, country) -> listings on that market
        for key, ticker, country, n, lei in conn.execute(
                "SELECT l.key, l.ticker, l.country, l.n, s.lei FROM listings l LEFT JOIN securities s ON s.key = l.key "
                "ORDER BY l.key, l.ticker, l.country"):
            listed.add(key)
            t = norm_ticker(ticker)
            if not t:
                continue
            cand = (key, (lei or "").strip() or None, n or 0)
            if country is None:
                self._unknown.setdefault(t, []).append(cand)
            elif country == "US":
                self._us.setdefault(t, []).append(cand)
            if country:
                self._abroad.setdefault((t, country), []).append(cand)
        self._primary: dict[str, list[tuple]] = {}    # securities.ticker -> (key, lei, issuer country, has listings)
        for key, ticker, lei, country in conn.execute(
                "SELECT key, ticker, lei, country FROM securities WHERE ticker IS NOT NULL ORDER BY key"):
            t = norm_ticker(ticker)
            if t:
                self._primary.setdefault(t, []).append((key, (lei or "").strip() or None, country, key in listed))

    def plain(self, ticker: str) -> list[tuple]:
        """Candidates for a plain (US) line: its US listings (listings whose market is unknown only when there is no US
        one), and companies whose own row carries it but have no listing."""
        listed = self._us.get(ticker) or self._unknown.get(ticker, [])
        return listed + [(k, lei, 0) for k, lei, _, has in self._primary.get(ticker, []) if not has]

    def abroad(self, code: str, country: str) -> list[tuple]:
        """Candidates for a CODE.XX line: listings of CODE on that market, and companies of that country whose own row
        carries CODE."""
        return self._abroad.get((code, country), []) + [(k, lei, 0) for k, lei, c, _ in self._primary.get(code, [])
                                                        if (c or "").upper() == country]


class _Ctx:
    """Lookups shared by every fund built in one run."""

    def __init__(self, conn, banned: idcheck.Banned | None = None):
        self.conn = conn
        self._funds = None
        self._by_lei = None
        self._figi_lei = None
        self._banned = banned
        self._sec: dict[str, dict | None] = {}
        self._tickers: dict[str, str | None] | None = None
        self._with_positions: set[str] | None = None
        self._sec_by_ticker = None
        self._pos: OrderedDict[str, list[dict]] = OrderedDict()
        self._pos_rows = 0
        self._leaf: OrderedDict[str, list[tuple[float, dict]]] = OrderedDict()
        self._leaf_rows = 0
        self._bond: dict[str, float] = {}
        self.kept_sec: set[str] = set()     # series whose fresh file was set aside: too many lines match no company

    @property
    def funds(self) -> dict[str, dict]:
        if self._funds is None:
            cur = self.conn.execute("SELECT series_key, name, lei, net_assets, report_date, filed, form, accession, url, dur, ig "
                                    "FROM funds ORDER BY series_key")
            cols = [c[0] for c in cur.description]
            self._funds = {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}
        return self._funds

    @property
    def by_lei(self) -> dict[str, str]:
        if self._by_lei is None:
            self._by_lei = {}
            for key, f in self.funds.items():
                lei = (f["lei"] or "").strip().upper()
                if lei:
                    self._by_lei.setdefault(lei, key)
        return self._by_lei

    @property
    def figi_lei(self) -> dict[str, str]:
        """FIGI -> (LEI, registrants): the LEI two thirds of the registrants holding it name (`identify.figi_leis`), so a
        fund that omits an LEI, or files a stray one that enough registrants contradict, keys like the others."""
        if self._figi_lei is None:
            self._figi_lei = identify.figi_leis(self.conn)
        return self._figi_lei

    @property
    def banned(self) -> idcheck.Banned:
        """Every real CUSIP and ISIN in `positions`: the set the publish guard checks against."""
        if self._banned is None:
            self._banned = idcheck.Banned(self.conn)
        return self._banned

    def registrant(self, series_key: str) -> str | None:
        """The CIK of the registrant a fund series files under (from its tickers, else its filings), or None."""
        for sql in ("SELECT cik FROM tickers WHERE series_key = ? AND cik IS NOT NULL LIMIT 1",
                    "SELECT cik FROM filings WHERE series_key = ? AND cik IS NOT NULL ORDER BY filed DESC LIMIT 1"):
            row = self.conn.execute(sql, (series_key,)).fetchone()
            if row:
                return row[0]
        return None

    def street(self, series_key: str) -> str | None:
        """The street name for the whole series, when one covers all its tickers (`names.series_street`), else None."""
        rows = self.conn.execute("SELECT ticker, class_id FROM tickers WHERE series_key = ?", (series_key,)).fetchall()
        return names.series_street(rows) if rows else None

    def security(self, key: str) -> dict | None:
        if key not in self._sec:
            row = self.conn.execute("SELECT name, ticker, sector, country, size, style FROM securities WHERE key = ?", (key,)).fetchone()
            self._sec[key] = dict(zip(("name", "ticker", "sector", "country", "size", "style"), row)) if row else None
        return self._sec[key]

    @property
    def sec_by_ticker(self) -> "Tickers":
        """Every ticker a held company trades under, for the fresh ETF layer (see `Tickers`)."""
        if self._sec_by_ticker is None:
            self._sec_by_ticker = Tickers(self.conn)
        return self._sec_by_ticker

    def fresh(self, series_key: str) -> dict | None:
        """The accepted TickerInside file for a series, as {"ti": file, "url": page url}, or None."""
        row = self.conn.execute("SELECT payload, url FROM fresh WHERE series_key = ? AND accepted = 1", (series_key,)).fetchone()
        if not row or not row[0]:
            return None
        try:
            ti = json.loads(row[0])
        except ValueError:
            return None
        return {"ti": ti, "url": row[1] or ti.get("page_url")} if isinstance(ti, dict) else None

    def ticker_series(self, ticker: str | None) -> str | None:
        if not ticker:
            return None
        if self._tickers is None:
            self._tickers = dict(self.conn.execute("SELECT ticker, series_key FROM tickers"))
        return self._tickers.get(ticker)

    def positions(self, series_key: str) -> list[dict]:
        """A series' stored positions, in order. The lists are shared: callers read them and never change them."""
        hit = self._pos.get(series_key)
        if hit is not None:
            self._pos.move_to_end(series_key)
            return hit
        cur = self.conn.execute(
            "SELECT p.series_key, p.n, p.name, p.title, p.lei, p.cusip, p.isin, p.ticker, p.pct, p.asset_cat, p.issuer_cat, p.country, p.deriv_cat, "
            "m.figi AS m_figi, m.ticker AS m_ticker, m.name AS m_name "
            "FROM positions p LEFT JOIN idmap m ON m.id = COALESCE(p.isin, p.cusip) WHERE p.series_key = ? ORDER BY p.n", (series_key,))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self._pos[series_key] = rows
        self._pos_rows += len(rows)
        while self._pos_rows > POSITIONS_CACHE_ROWS and len(self._pos) > 1:
            self._pos_rows -= len(self._pos.popitem(last=False)[1])
        return rows

    def has_positions(self, series_key: str) -> bool:
        if self._with_positions is None:
            self._with_positions = {s for (s,) in self.conn.execute("SELECT DISTINCT series_key FROM positions")}
        return series_key in self._with_positions

    def bond_share(self, series: str) -> float:
        """The long share of a fund's own positions that are bonds."""
        if series not in self._bond:
            self._bond[series] = sum(float(p["pct"]) for p in self.positions(series)
                                     if p["pct"] is not None and p["pct"] > 0
                                     and asset_type(p["asset_cat"], p["issuer_cat"], p["deriv_cat"]) == "bond")
        return self._bond[series]

    def leaf(self, series: str) -> list[tuple[float, dict]] | None:
        """The rows of an underlying fund that holds no fund we look through, at its own weights (see _expand)."""
        hit = self._leaf.get(series)
        if hit is not None:
            self._leaf.move_to_end(series)
        return hit

    def keep_leaf(self, series: str, rows: list[tuple[float, dict]]) -> None:
        self._leaf[series] = rows
        self._leaf_rows += len(rows)
        while self._leaf_rows > LEAF_CACHE_ROWS and len(self._leaf) > 1:
            self._leaf_rows -= len(self._leaf.popitem(last=False)[1])

    def child_of(self, pos: dict, current: str, by_ticker: bool = True) -> str | None:
        """The series a position stands for: by LEI, else CUSIP/ISIN -> ticker -> series, else the position's own ticker.

        With by_ticker False only the LEI counts (a ticker can be shared by a foreign listing and a US fund class)."""
        lei = (pos["lei"] or "").strip().upper()
        cands = [self.by_lei.get(lei)] if lei else []
        if by_ticker:
            cands += [self.ticker_series(pos["m_ticker"]), self.ticker_series(pos["ticker"])]
        for c in cands:
            if c and c != current and c in self.funds and self.has_positions(c):
                return c
        return None


def _key(ctx: _Ctx, pos: dict) -> str:
    if pos.get("key"):  # the fresh ETF layer already matched this holding to an issuer key
        return pos["key"]
    idrow = {"figi": pos["m_figi"], "ticker": pos["m_ticker"], "name": pos["m_name"]}
    return identify.position_key(pos, idrow, ctx.figi_lei)   # the same key classify.build_securities gives it


def _banned(pos: dict) -> set[str]:
    """Identifiers that must never be published for this position: its CUSIP, ISIN and the CUSIP inside a US/CA ISIN."""
    out = set()
    for v in (pos["cusip"], pos["isin"]):
        if v and v.strip():
            out.add(v.strip().upper())
    isin = (pos["isin"] or "").strip().upper()
    if len(isin) == 12 and isin[:2] in ("US", "CA"):
        out.add(isin[2:11])
    return out


def _has(text: str | None, banned: set[str]) -> bool:
    up = (text or "").upper()
    return any(b in up for b in banned)


def _strip(text: str | None, banned: set[str]) -> str | None:
    for b in sorted(banned, key=len, reverse=True):  # an ISIN before the CUSIP inside it, or a fragment like "US5" is left
        if text and text.isascii() and b.isascii() and b not in text.upper():
            continue                                 # nothing to take out (the same test re.I makes, for ASCII text)
        text = re.sub(re.escape(b), "", text or "", flags=re.I)
    text = " ".join((text or "").split())
    return text or None


def _scrub(ctx: _Ctx, text: str | None) -> str | None:
    """Text with any real CUSIP or ISIN, and any token shaped like one, taken out (idcheck.Banned.scrub)."""
    return ctx.banned.scrub(text)


def _row(ctx: _Ctx, pos: dict, weight: float, via: str | None) -> dict:
    a = asset_type(pos["asset_cat"], pos["issuer_cat"], pos["deriv_cat"])
    k = _key(ctx, pos)
    sec = ctx.security(k) or {}  # looked up under the original key, before any rewrite below
    banned = _banned(pos)
    if _has(k, banned) or (k.startswith("U:") and k == f"U:{pos['isin'] or pos['cusip']}") or ctx.banned.flags(k):
        k = f"U:{pos['series_key']}:{pos['n']}"
    c = classify.home_country(sec.get("country") or pos["country"] or None)
    t = sec.get("ticker") or pos["m_ticker"] or pos["ticker"] or None
    sector = sec.get("sector")
    row = {"k": k, "a": a, "w": weight, "via": via, "c": c,
           "n": _scrub(ctx, _strip(sec.get("name") or pos["name"] or pos["title"], banned)),
           "t": None if _has(t, banned) or ctx.banned.flags(t) else t,
           "sec": sector if sector in classify.SECTORS else None, "sz": sec.get("size") or None,
           "ss": (sec["size"] + sec["style"]) if sec.get("size") and sec.get("style") else None,
           "bt": None}
    if a == "bond":
        # A bond with no issuer category (and not an ABS) is unknown, so it goes to bondmix not_classified, not corporate.
        row["bt"] = bond_type(pos["issuer_cat"], pos["asset_cat"]) if (pos["issuer_cat"] or (pos["asset_cat"] or "").upper().startswith("ABS")) else NC
    return row


US_OR_UNKNOWN = ("", "US")


def _looks_through(ctx: _Ctx, pos: dict, series: str) -> str | None:
    """The fund series a position stands for, or None.

    A position coded as a fund (EC + RF) is matched every way child_of knows. One coded as equity or other is a fund
    only when its LEI is a fund series we hold, or, if it is a US holding (or its country is not given), when its
    mapped or own ticker is: a foreign stock can share its symbol with a US fund class."""
    a = asset_type(pos["asset_cat"], pos["issuer_cat"], pos["deriv_cat"])
    if a == "fund":
        return ctx.child_of(pos, series)
    if a in ("stock", "other"):
        return ctx.child_of(pos, series, by_ticker=(pos["country"] or "").strip().upper() in US_OR_UNKNOWN)
    return None


def _expand(ctx: _Ctx, series: str, weight: float, depth: int, visited: frozenset, via: str | None, rows: list, fof: dict) -> None:
    """Append the rows of `series` at `weight`, looking through the funds it holds (MAX_DEPTH levels, no cycles).

    An underlying fund that holds no fund we look through gives the same rows wherever it sits, apart from weight
    and `via`; its rows are kept (ctx.leaf) for the next fund of funds that holds it."""
    if depth:
        leaf = ctx.leaf(series)
        if leaf is not None:
            rows.extend({**r, "w": pw * weight, "via": via} for pw, r in leaf)
            return
    unit: list | None = [] if 0 < depth < MAX_DEPTH else None
    for pos in ctx.positions(series):
        pw = float(pos["pct"]) if pos["pct"] is not None else None
        if pw is None:
            continue
        w = pw * weight
        if depth < MAX_DEPTH:
            child = _looks_through(ctx, pos, series)
            if child:
                unit = None
                if child not in visited:
                    if depth == 0:
                        fof[child] = fof.get(child, 0.0) + w
                    _expand(ctx, child, w, depth + 1, visited | {child}, via or child, rows, fof)
                    continue
        row = _row(ctx, pos, w, via)
        rows.append(row)
        if unit is not None:
            unit.append((pw, row))
    if unit is not None:
        ctx.keep_leaf(series, [(pw, {**r, "w": None, "via": None}) for pw, r in unit])


def _zero(keys) -> dict:
    d = {k: 0.0 for k in keys}
    d[NC] = 0.0
    return d


def _share(d: dict, base: float) -> dict:
    return {k: _r(v / base) if base else 0.0 for k, v in d.items()}


def _exposures(rows: list, rem: float) -> dict:
    long_, short = _zero(ALLOC_KEYS[:-1]), _zero(ALLOC_KEYS[:-1])
    sector, region, ss, mix = _zero(classify.SECTORS), _zero(REGIONS), _zero(SIZE_STYLES), _zero(BOND_TYPES)
    stock_base = bond_base = 0.0
    for r in rows:
        a, w = r["a"], r["w"]
        if a == "stock":
            bucket = "us_stock" if r["c"] == "US" else "intl_stock" if r["c"] else NC
        elif a == "fund":
            bucket = NC
        elif a in ("bond", "cash"):
            bucket = a
        else:
            bucket = "other"
        side = long_ if w > 0 else short
        side[bucket] += abs(w)
        if w > 0 and a == "stock":
            stock_base += w
            sector[r["sec"] if r["sec"] in sector else NC] += w
            reg = classify.region_for(r["c"])
            region[reg if reg in region else NC] += w
            ss[r["ss"] if r["ss"] in ss else NC] += w
        elif w > 0 and a == "bond":
            bond_base += w
            mix[r["bt"] if r["bt"] in mix else NC] += w
    (long_ if rem > 0 else short)["cash"] += abs(rem)
    net = {k: long_[k] - short[k] for k in long_}
    return {"alloc": {"long": {k: _r(v) for k, v in long_.items()}, "short": {k: _r(v) for k, v in short.items()},
                      "net": {k: _r(v) for k, v in net.items()}},
            "sector": _share(sector, stock_base), "region": _share(region, stock_base), "ss": _share(ss, stock_base),
            "bondmix": _share(mix, bond_base)}


MAX_BOND_DUR = 35.0        # a bond-part duration above this is a derivative overlay inflating dv01, not a real figure
MIN_BOND_SHARE = 0.02      # below this the fund holds no real bond part to give a duration for


def _bond_share(ctx: _Ctx, series: str) -> float:
    """The long share of a fund's own positions that are bonds."""
    return ctx.bond_share(series)


def _bond_part_dur(ctx: _Ctx, series: str) -> float | None:
    """A fund's filed duration (dv01 over the whole fund) as the duration of its bond part; None under 2% bonds or unknown."""
    dur, share = ctx.funds[series]["dur"], _bond_share(ctx, series)
    part = dur / share if dur is not None and share >= MIN_BOND_SHARE else None
    return part if part is not None and part <= MAX_BOND_DUR else None


def _bond_stats(ctx: _Ctx, series: str, fof: dict, bond_share: float) -> dict:
    """`dur` is the duration of the fund's bond holdings, in years: the filing's duration is dv01 over the whole fund's
    net assets, so a fund that also holds stocks and cash is divided by its long bond share to give the bond part alone.
    A fund of funds takes the child-weighted mean of its children's bond-part durations. `ig` is the share of credit-spread
    sensitivity that sits in investment-grade debt (0 to 1)."""
    fund = ctx.funds.get(series) or {"dur": None, "ig": None}
    out = {}
    for field in ("dur", "ig"):
        vals = [(w, v) for c, w in fof.items()
                if (v := _bond_part_dur(ctx, c) if field == "dur" else ctx.funds[c][field]) is not None]
        total = sum(w for w, _ in vals)
        if vals and total:
            out[field] = _r(sum(w * v for w, v in vals) / total) if field == "ig" else round(sum(w * v for w, v in vals) / total, 4)
        elif field == "dur":
            part = fund["dur"] / bond_share if fund["dur"] is not None and bond_share >= MIN_BOND_SHARE else None
            out[field] = round(part, 4) if part is not None and part <= MAX_BOND_DUR else None
        else:
            out[field] = fund[field]
    return out


def build_fund(conn, series_key: str, _ctx: _Ctx | None = None, use_fresh: bool = True, today: date | None = None) -> dict:
    """The `h/` document for one fund series.

    When the series has an accepted TickerInside file (and `use_fresh`), its direct positions come from
    that file and the SEC version's date, source and link move to `alt`. A series with SEC positions keeps them when
    too much of the file matches no company (`fresh.matched_enough`). `use_fresh=False` builds the SEC version.
    """
    ctx = _ctx or _Ctx(conn)
    fund = ctx.funds.get(series_key)
    fresh = ctx.fresh(series_key) if use_fresh else None
    if fresh:
        from pipeline import fresh as fresh_layer  # not at the top: fresh imports this module
        if not fresh_layer.usable(fresh["ti"], fund, today or date.today()):
            fresh = None  # a stale file, or one no newer than the SEC filing, never overrides it
    lines = []
    if fresh:
        lines = fresh_layer.to_positions(fresh["ti"], conn, ctx)
        if fund is not None and ctx.has_positions(series_key) and not fresh_layer.matched_enough(lines):
            ctx.kept_sec.add(series_key)
            fresh = None
    if fund is None and fresh is None:
        raise KeyError(series_key)
    rows: list[dict] = []
    fof: dict[str, float] = {}
    if fresh:
        for p in lines:
            p["series_key"] = p["series_key"] or series_key       # a rewritten key reads U:{this fund}:{n}
            rows.append(_row(ctx, p, p["pct"], None))
    else:
        _expand(ctx, series_key, 1.0, 0, frozenset({series_key}), None, rows, fof)

    rem = 1.0 - sum(r["w"] for r in rows)
    x = _exposures(rows, rem)
    x["bond"] = _bond_stats(ctx, series_key, fof, _bond_share(ctx, series_key))

    merged: dict[tuple, dict] = {}
    for r in rows:
        m = merged.get((r["k"], r["a"]))
        if m is None:
            merged[(r["k"], r["a"])] = dict(r)
        else:
            m["w"] += r["w"]
            if m["via"] != r["via"]:
                m["via"] = None
            for f in ("n", "t", "c", "sec", "sz", "ss"):
                m[f] = m[f] or r[f]
    pos, other = [], 0.0
    for m in merged.values():
        if abs(m["w"]) < FOLD_BELOW:
            other += m["w"]
            continue
        row = {"k": m["k"], "n": m["n"], "t": m["t"], "a": m["a"], "p": _r(m["w"]), "c": m["c"],
               "sec": m["sec"], "sz": m["sz"], "ss": m["ss"], "via": m["via"]}
        pos.append({k: v for k, v in row.items() if v is not None})
    pos.sort(key=lambda p: (-p["p"], p["k"]))

    total_long = sum(x["alloc"]["long"].values())
    deriv = [abs(r["w"]) for r in rows if r["a"] == "derivative"]
    partial = sum(deriv) >= PARTIAL_DERIVATIVES or (rem >= PARTIAL_CASH and bool(deriv))
    if fresh and abs(rem) > PARTIAL_FRESH_CASH:  # stock lines only: a big unlisted remainder is not really cash
        partial = True
    if fresh:
        ti = fresh["ti"]
        head = {"n": (fund or {}).get("name") or ti.get("name"), "asof": ti.get("holdings_as_of"), "filed": ti.get("as_of"),
                "src": "tickerinside", "url": fresh["url"], "na": fund["net_assets"] if fund else None}
        alt = {"asof": fund["report_date"], "src": "sec_nport", "url": fund["url"]} if fund else None
    else:
        head = {"n": fund["name"], "asof": fund["report_date"], "filed": fund["filed"], "src": "sec_nport",
                "url": fund["url"], "na": fund["net_assets"]}
        alt = None
    shown, filed = names.publish(head["n"], cik=ctx.registrant(series_key), street=ctx.street(series_key))
    head["n"], nf = _scrub(ctx, shown), _scrub(ctx, filed)
    if nf:
        head["nf"] = nf
    doc = {
        "s": series_key, **head,
        "cov": _r(1 - x["alloc"]["long"][NC] / total_long) if total_long else None,
        "partial": partial, "stale": False,
        "fof": [{"s": c, "w": _r(w), "asof": ctx.funds[c]["report_date"]} for c, w in sorted(fof.items())],
        "x": x, "pos": pos, "other": _r(other), "alt": alt,
    }
    # last line of defence: never publish a CUSIP or ISIN. Only text fields are scanned, so digits
    # inside a url or net assets cannot falsely match an all-numeric CUSIP. Everything was scrubbed above,
    # so this fires only if the scrub missed something.
    texts = [t for t in (doc["n"], doc.get("nf")) if t] + [v for r in doc["fof"] + doc["pos"] for v in r.values() if isinstance(v, str)]
    if any(ctx.banned.flags(t) for t in texts):
        raise ValueError(f"{series_key}: document still carries a CUSIP or ISIN")
    return doc


def all_funds(conn, today: date | None = None, banned: idcheck.Banned | None = None) -> Iterator[tuple[str, dict]]:
    """Every fund's document, by series key. One bad fund is logged and skipped.

    `banned` is the publish guard's identifier set, when the caller already built it (it is the same scan)."""
    ctx = _Ctx(conn, banned)
    fresh_only = [r[0] for r in conn.execute(
        "SELECT series_key FROM fresh WHERE accepted = 1 AND series_key IN (SELECT series_key FROM tickers WHERE kind = 'etf')")]
    for key in sorted(set(ctx.funds) | set(fresh_only)):
        try:
            doc = build_fund(conn, key, ctx, today=today)
        except Exception:
            log.exception("rollup failed for %s; skipped", key)
            continue
        yield key, doc
    from pipeline import fresh  # not at the top: fresh imports this module
    fresh.log_kept_sec(len(ctx.kept_sec))
