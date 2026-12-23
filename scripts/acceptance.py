"""Acceptance check for the published fund library (Task 14).

    python scripts/acceptance.py                       # the live site
    python scripts/acceptance.py --base site           # a local build
    python scripts/acceptance.py --base https://example.org/fund-library/

Reads manifest.json, tickers.json, fees.json, stocks.json and regions.json, then the h/ file of each ticker below, and prints one row per check:
OK, FAIL or NOTE, the ticker, what was expected and what was found. Exit status 1 if any row is FAIL.
An unknown value is never read as zero: a missing fee or count is a FAIL "missing".
Only tickers and published field names appear here. No keys, no identifiers.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

LIVE = "https://devanaire02.github.io/fund-library/"
USER_AGENT = "fund-library-acceptance"
FEE_TOL = 0.00005
COUNT_TOL = 0.15
STYLE_MIN = 0.80
SECTOR_NC_MAX = 0.02       # an index fund's stock with no sector: at most this share
OPTIONAL_NOTE = "MISSING (see docs/acceptance.md)"

# ticker -> what to check. net/gross/fl are fees.json fields (g, n, fl) for the ticker's class; count is the number of
# the fund's own positions in its h/ file (rows with `via` set came through an underlying fund and are not counted).
SPEC: dict[str, dict] = {
    "AIS": {"count": 57, "net": 0.0075},
    "CHAT": {"count": 48, "net": 0.0075},
    "ARTY": {"count": 65, "net": 0.0047, "alt_ok": True},   # SEC's 65, or the TickerInside file when fresher (alt set)
    "GFIRX": {"partial": True, "gross": 0.0165, "net": 0.0091},
    "FMIHX": {"count": 25, "net": 0.0084},
    "VADAX": {"count": 509, "net": 0.0052, "fl": 0.055},
    "FSCHX": {"count": 30, "net": 0.0068},
    "AGTHX": {"net": 0.0058, "fl": 0.0575},
    "FXAIX": {"net": 0.00015},
    "VTSAX": {"net": 0.0004, "same_as": "VTI"},
    "VFIFX": {"fof": 4, "via_name": "AAPL"},
    "SPY": {"count": 504, "net": 0.000945, "sector_nc": SECTOR_NC_MAX},
    "IVV": {"sector_nc": SECTOR_NC_MAX},
    "OPOCX": {"optional": True},
}
# One company, one key: a company in the first fund's h/ file (under any of the tickers given) carries the same key in the
# second fund's file, where the ticker named is held. (reference ticker, its tickers, other ticker, the ticker it holds)
SAME_KEY = [
    ("VTSAX", ("AMZN",), "IVV", "AMZN"),
    ("VTSAX", ("GOOGL", "GOOG"), "IVV", "GOOG"),     # Alphabet's two classes: GOOG merges into Alphabet's row
]
# Where well-known companies sit on VTI's size & style grid: ticker -> the cells that are right for it.
STYLE_PLACES = {"NVDA": {"LG"}, "AVGO": {"LG"}, "LLY": {"LG"}, "PLTR": {"LG"},
                "CVX": {"LV"}, "VZ": {"LV"}, "PFE": {"LV"}, "BAC": {"LV"},
                **{t: {"LB", "LG"} for t in ("COST", "V", "MA", "NFLX", "BKNG", "AMZN", "MSFT")}}
# Reviewed sector corrections that must show: fund -> {ticker in that fund's h/ file: its sector}.
SECTOR_PLACES = {"VTI": {"BRK/B": "financials", "TMO": "healthcare", "LRCX": "technology", "WMB": "energy", "HUM": "healthcare"},
                 "VT": {"ASMLF": "technology", "BABAF": "consumer_cyclical"}}
REGIONS_MIN = 60           # regions.json lists at least this many countries
# stocks.json: each of these stocks carries, as its company key, the key VOO's h/ file gives the same ticker. The file stays small.
STOCKS_FUND = "VOO"
STOCKS_TICKERS = ("AAPL", "NVDA")
STOCKS_MAX_BYTES = 3_000_000
FEE_FIELDS = (("gross", "g"), ("net", "n"), ("fl", "fl"))


class FetchError(Exception):
    pass


class Site:
    """The published files, from a URL or a local folder. Remembers the size of each file it read."""

    def __init__(self, base: str):
        self.url = base.startswith(("http://", "https://"))
        self.base = base if not self.url else base.rstrip("/") + "/"
        self.sizes: dict[str, int] = {}
        self._json: dict[str, object] = {}

    def raw(self, path: str) -> bytes:
        try:
            if self.url:
                req = urllib.request.Request(self.base + path, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
            else:
                data = (Path(self.base) / path).read_bytes()
        except (urllib.error.URLError, OSError) as e:
            raise FetchError(f"{path}: {getattr(e, 'reason', None) or e}") from None
        self.sizes[path] = len(data)
        return data

    def json(self, path: str):
        if path not in self._json:
            try:
                self._json[path] = json.loads(self.raw(path))
            except ValueError:
                raise FetchError(f"{path}: not valid JSON") from None
        return self._json[path]


class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, str, str]] = []

    def add(self, status: str, who: str, expected: str, found: str) -> None:
        self.rows.append((status, who, expected, found))
        print(f"{status:<5} {who:<12} {expected:<40} {found}")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.rows if r[0] == "FAIL")


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def check_fee(rep: Report, who: str, label: str, want: float, row: dict | None, field: str) -> None:
    exp = f"{label} {want}"
    found = None if row is None else row.get(field)
    if found is None:
        rep.add("FAIL", who, exp, f"missing ({field} absent)")
    elif not _num(found):
        rep.add("FAIL", who, exp, f"not a number: {found!r}")
    elif abs(found - want) <= FEE_TOL + 1e-12:
        rep.add("OK", who, exp, str(found))
    else:
        rep.add("FAIL", who, exp, f"{found} (off by {abs(found - want):.6f})")


def own_positions(doc: dict) -> list[dict]:
    """The fund's direct positions: rows that did not come through an underlying fund."""
    return [p for p in doc.get("pos") or [] if not p.get("via")]


def check_count(rep: Report, who: str, want: int, doc: dict, alt_ok: bool) -> None:
    n = len(own_positions(doc))
    src = doc.get("src")
    exp = f"~{want} positions"
    if alt_ok and doc.get("alt"):
        rep.add("OK", who, exp + " or fresher file", f"{n} positions from {src}, alt set")
        return
    ok = abs(n - want) <= COUNT_TOL * want
    rep.add("OK" if ok else "FAIL", who, exp + f" (+/-{int(COUNT_TOL * 100)}%)", f"{n} positions from {src}")


def check_ticker(rep: Report, site: Site, tickers: dict, fees: dict, t: str, want: dict) -> None:
    entry = tickers.get(t)
    if entry is None:
        if want.get("optional"):
            rep.add("NOTE", t, "resolves, or documented as missing", OPTIONAL_NOTE)
        else:
            rep.add("FAIL", t, "ticker in tickers.json", "missing")
        return
    if want.get("optional"):
        rep.add("OK", t, "resolves", f"series {entry.get('s')}")
    row = fees.get(entry.get("c"))
    for label, field in FEE_FIELDS:
        if label in want:
            check_fee(rep, t, label, want[label], row, field)
    if "same_as" in want:
        other = tickers.get(want["same_as"], {}).get("s")
        same = other is not None and other == entry.get("s")
        rep.add("OK" if same else "FAIL", t, f"same h/ file as {want['same_as']}",
                f"{entry.get('s')} vs {other}")
    if not any(k in want for k in ("count", "partial", "fof", "sector_nc")):
        return
    try:
        series = entry["s"]
        doc = site.json("h/" + series.replace(":", "_") + ".json")
    except (KeyError, FetchError) as e:
        rep.add("FAIL", t, "h/ file", f"missing ({e})")
        return
    if "count" in want:
        check_count(rep, t, want["count"], doc, bool(want.get("alt_ok")))
    if "partial" in want:
        got = doc.get("partial")
        rep.add("OK" if got is want["partial"] else "FAIL", t, f"partial {want['partial']}", f"partial {got}")
    if "sector_nc" in want:
        check_sector(rep, t, want["sector_nc"], doc)
    if "fof" in want:
        n = len(doc.get("fof") or [])
        rep.add("OK" if n == want["fof"] else "FAIL", t, f"fof lists {want['fof']} funds", f"{n} funds")
        name = want["via_name"]
        hit = [p for p in doc.get("pos") or [] if p.get("t") == name and p.get("via")]
        rep.add("OK" if hit else "FAIL", t, "Apple appears with via set",
                f"via {hit[0]['via']}" if hit else "Apple absent or without via")


def check_sector(rep: Report, who: str, most: float, doc: dict) -> None:
    exp = f"sector not classified <= {most * 100:.0f}%"
    nc = ((doc.get("x") or {}).get("sector") or {}).get("not_classified")
    if not _num(nc):
        rep.add("FAIL", who, exp, "missing (x.sector.not_classified absent)")
    else:
        rep.add("OK" if nc <= most + 1e-12 else "FAIL", who, exp, f"{nc * 100:.1f}%")


def _h(site: Site, tickers: dict, t: str) -> dict:
    entry = tickers.get(t)
    if not entry or not entry.get("s"):
        raise FetchError(f"{t} not in tickers.json")
    return site.json("h/" + entry["s"].replace(":", "_") + ".json")


def check_same_key(rep: Report, site: Site, tickers: dict, ref: str, names: tuple, other: str, name: str) -> None:
    """The company `ref` holds as one of `names` is held in `other` under the same key: a row for `name` carries it, or
    (when the company's classes merged into one row shown under another ticker) a row with that key is there. Keys
    themselves are not printed."""
    exp = f"{name} same company key as {ref}"
    try:
        ref_doc, doc = _h(site, tickers, ref), _h(site, tickers, other)
    except FetchError as e:
        rep.add("FAIL", other, exp, f"h/ file missing ({e})")
        return
    keys = {p.get("k") for p in own_positions(ref_doc) if p.get("t") in names}
    if len(keys) != 1:
        rep.add("FAIL", other, exp, f"missing in {ref}" if not keys else f"split across {len(keys)} keys in {ref}")
        return
    key = keys.pop()
    rows = own_positions(doc)
    if any(p.get("k") == f"T:{name}" for p in rows):
        rep.add("FAIL", other, exp, f"{name} unmatched (keyed by its ticker alone)")
        return
    named = [p for p in rows if p.get("t") == name]
    if named:
        bad = [p for p in named if p.get("k") != key]
        rep.add("FAIL" if bad else "OK", other, exp, "under another key" if bad else f"same key, shown as {name}")
        return
    merged = [p for p in rows if p.get("k") == key]
    rep.add("OK" if merged else "FAIL", other, exp,
            f"same key, shown as {merged[0].get('t')}" if merged else f"{name} absent")


def check_stocks(rep: Report, site: Site, tickers: dict) -> None:
    """stocks.json is there, is under STOCKS_MAX_BYTES, and gives each of STOCKS_TICKERS the key the fund's own position
    for that ticker carries. Keys themselves are not printed."""
    try:
        stocks = site.json("stocks.json")
    except FetchError as e:
        rep.add("FAIL", "stocks", "stocks.json readable", str(e))
        return
    n = site.sizes.get("stocks.json", 0)
    rep.add("OK" if n <= STOCKS_MAX_BYTES else "FAIL", "stocks", f"stocks.json <= {STOCKS_MAX_BYTES:,} bytes", f"{n:,} bytes")
    try:
        rows = own_positions(_h(site, tickers, STOCKS_FUND))
    except FetchError as e:
        for t in STOCKS_TICKERS:
            rep.add("FAIL", t, f"stocks.json key same as {STOCKS_FUND}", f"{STOCKS_FUND} h/ file missing ({e})")
        return
    for t in STOCKS_TICKERS:
        exp = f"stocks.json key same as {STOCKS_FUND}"
        keys = {p.get("k") for p in rows if p.get("t") == t and p.get("k")}
        got = (stocks.get(t) or {}).get("k") if isinstance(stocks, dict) else None
        if not keys:
            rep.add("FAIL", t, exp, f"missing in {STOCKS_FUND}")
        elif len(keys) > 1:
            rep.add("FAIL", t, exp, f"split across {len(keys)} keys in {STOCKS_FUND}")
        elif not got:
            rep.add("FAIL", t, exp, "missing (stocks.json has no key for it)")
        elif got in keys:
            rep.add("OK", t, exp, "same key")
        else:
            rep.add("FAIL", t, exp, "under another key")


def style_share(doc: dict) -> float | None:
    """Share of the fund's long stock that carries a size & style: the published rollup, else the positions."""
    ss = (doc.get("x") or {}).get("ss")
    if isinstance(ss, dict) and _num(ss.get("not_classified")):
        return 1 - ss["not_classified"]
    stock = [p for p in doc.get("pos") or [] if p.get("a") == "stock" and _num(p.get("p")) and p["p"] > 0]
    total = sum(p["p"] for p in stock)
    if not total:
        return None
    return sum(p["p"] for p in stock if p.get("ss")) / total


def check_manifest(rep: Report, manifest: dict) -> bool:
    """Returns True when sec_facts is still waiting."""
    dropped = (manifest.get("counts") or {}).get("dropped")
    if dropped is None:
        rep.add("FAIL", "manifest", "counts.dropped == 0", "missing")
    else:
        rep.add("OK" if dropped == 0 else "FAIL", "manifest", "counts.dropped == 0", f"dropped {dropped}")
    waiting = False
    for name, src in sorted((manifest.get("sources") or {}).items()):
        if not isinstance(src, dict):
            rep.add("FAIL", name, "source ok", f"not an object: {src!r}")
            continue
        if src.get("skipped"):
            rep.add("NOTE", name, "source ok", f"skipped: {src['skipped']}")
        elif src.get("ok") is True:
            rep.add("OK", name, "source ok", "ok")
        else:
            rep.add("FAIL", name, "source ok", f"ok {src.get('ok')!r}")
        if src.get("waiting"):
            rep.add("NOTE", name, "not waiting", f"waiting {src['waiting']}")
            waiting = waiting or name == "sec_facts"
        if name == "sec_facts" and src.get("month"):
            rep.add("NOTE", name, "month", str(src["month"]))
        if name == "openfigi" and src.get("backlog"):
            rep.add("NOTE", name, "backlog 0", f"backlog {src['backlog']}")
    return waiting


def check_style(rep: Report, site: Site, tickers: dict, waiting: bool) -> None:
    exp = f"size & style share >= {int(STYLE_MIN * 100)}%"
    entry = tickers.get("VTI")
    try:
        doc = site.json("h/" + entry["s"].replace(":", "_") + ".json")
    except (TypeError, KeyError, FetchError) as e:
        rep.add("NOTE" if waiting else "FAIL", "VTI", exp, f"unknown ({e})")
        return
    share = style_share(doc)
    if share is None:
        rep.add("NOTE" if waiting else "FAIL", "VTI", exp, "unknown: no stock weight")
    elif share >= STYLE_MIN:
        rep.add("OK", "VTI", exp, f"{share * 100:.1f}%")
    else:
        rep.add("NOTE" if waiting else "FAIL", "VTI", exp, f"{share * 100:.1f}%" + (" (sec_facts waiting)" if waiting else ""))


def check_style_places(rep: Report, site: Site, tickers: dict, waiting: bool) -> None:
    """Each of STYLE_PLACES is in VTI's h/ file, in one of its cells. While the style step waits, a miss is a NOTE."""
    try:
        rows = own_positions(_h(site, tickers, "VTI"))
    except FetchError as e:
        rows, why = [], f"missing (h/ file: {e})"
    else:
        why = "missing (not in VTI)"
    miss, note = ("NOTE", " (sec_facts waiting)") if waiting else ("FAIL", "")
    for t, cells in STYLE_PLACES.items():
        exp = "size & style " + " or ".join(sorted(cells))
        held = [p for p in rows if p.get("t") == t]
        if not held:
            rep.add(miss, t, exp, why + note)
            continue
        got = sorted({p.get("ss") or "missing" for p in held})
        ok = set(got) <= cells
        rep.add("OK" if ok else miss, t, exp, ", ".join(got) + ("" if ok else note))


def check_sector_places(rep: Report, site: Site, tickers: dict) -> None:
    """Each of SECTOR_PLACES is in its fund's h/ file, under its sector."""
    for fund, places in SECTOR_PLACES.items():
        try:
            rows = own_positions(_h(site, tickers, fund))
        except FetchError as e:
            rows, why = [], f"missing (h/ file: {e})"
        else:
            why = f"missing (not in {fund})"
        for t, want in places.items():
            held = [p for p in rows if p.get("t") == t]
            got = sorted({p.get("sec") or "missing" for p in held})
            rep.add("OK" if got == [want] else "FAIL", t, f"sector {want}", ", ".join(got) if held else why)


def check_regions(rep: Report, site: Site) -> None:
    exp = f"regions.json >= {REGIONS_MIN} countries"
    try:
        regions = site.json("regions.json")
    except FetchError as e:
        rep.add("FAIL", "regions", exp, str(e))
        return
    n = len(regions) if isinstance(regions, dict) else 0
    rep.add("OK" if n >= REGIONS_MIN else "FAIL", "regions", exp, f"{n} countries")


def report_sizes(rep: Report, site: Site) -> None:
    if site.url:
        for path, n in sorted(site.sizes.items()):
            rep.add("NOTE", "size", f"downloaded {path}", f"{n:,} bytes")
        return
    files = [p for p in Path(site.base).rglob("*") if p.is_file()] if Path(site.base).is_dir() else []
    if not files:
        return
    sizes = {p: p.stat().st_size for p in files}
    big = max(sizes, key=sizes.get)
    rep.add("NOTE", "size", "total site size", f"{sum(sizes.values()):,} bytes in {len(files)} files")
    rep.add("NOTE", "size", "largest file", f"{big.relative_to(site.base)} {sizes[big]:,} bytes")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Acceptance check for the published fund library.")
    ap.add_argument("--base", default=LIVE, help="site URL or a local folder (default: the live site)")
    args = ap.parse_args(argv)
    site, rep = Site(args.base), Report()
    print(f"{'':<5} {'':<12} {'expected':<40} found")

    waiting = False
    try:
        waiting = check_manifest(rep, site.json("manifest.json"))
    except FetchError as e:
        rep.add("FAIL", "manifest", "manifest.json readable", str(e))
    try:
        tickers, fees = site.json("tickers.json"), site.json("fees.json")
    except FetchError as e:
        rep.add("FAIL", "site", "tickers.json and fees.json readable", str(e))
        report_sizes(rep, site)
        print(f"\n{rep.failed} FAIL")
        return 1
    for t, want in SPEC.items():
        check_ticker(rep, site, tickers, fees, t, want)
    for ref, names, other, name in SAME_KEY:
        check_same_key(rep, site, tickers, ref, names, other, name)
    check_stocks(rep, site, tickers)
    check_style(rep, site, tickers, waiting)
    check_style_places(rep, site, tickers, waiting)
    check_sector_places(rep, site, tickers)
    check_regions(rep, site)
    report_sizes(rep, site)
    print(f"\n{len(rep.rows)} rows, {rep.failed} FAIL")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
