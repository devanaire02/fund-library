"""Ticker index: ticker -> the fund series and share class to look under."""
from __future__ import annotations

import json
import re
from pathlib import Path

from pipeline import net, store

ROOT = Path(__file__).resolve().parent.parent
MF_URL = "https://www.sec.gov/files/company_tickers_mf.json"
EXCH_URL = "https://www.sec.gov/files/company_tickers_exchange.json"


def _sym(v) -> str:
    return str(v).strip().upper()


def _rows(doc: dict, default_fields: list[str]) -> list[dict]:
    fields = doc.get("fields") or default_fields
    return [dict(zip(fields, r)) for r in doc.get("data", [])]


def _kind(sym: str, on_exchange: bool) -> str:
    """Nasdaq fund symbology: every mutual fund class has a 5-letter symbol ending in X (money market: XX).

    Any other symbol in the mutual-fund file is an exchange-listed share class, so an ETF. That is how
    Vanguard's ETF classes (VTI, VOO), which the exchange file leaves out, are told apart from mutual funds.
    """
    if len(sym) == 5 and sym.endswith("XX"):
        return "mmf"
    if on_exchange:
        return "etf"
    return "mf" if len(sym) == 5 and sym.endswith("X") else "etf"


def build_index(mf: dict, exch: dict, overrides: dict) -> dict[str, dict]:
    """ticker -> {series_key, class_id, cik, kind, name, asset, src}. Pure.

    Kind: an override's kind wins; otherwise see _kind. Only symbols in the mutual-fund file (and overrides) are indexed here; closed-end funds are added by `closed_end`. The exchange file lists
    every exchange-listed company, so it only says which fund symbols trade on an exchange.
    """
    listed = {_sym(r["ticker"]) for r in _rows(exch, ["cik", "name", "ticker", "exchange"]) if r.get("ticker")}
    best: dict[str, dict] = {}
    for r in _rows(mf, ["cik", "seriesId", "classId", "symbol"]):
        sym = _sym(r.get("symbol") or "")
        if not sym or not r.get("seriesId") or not r.get("classId"):
            continue
        # A symbol on two rows: the row whose (seriesId, classId) sorts last wins, in any input order.
        if sym in best and (best[sym]["series_key"], best[sym]["class_id"]) >= (r["seriesId"], r["classId"]):
            continue
        best[sym] = {"series_key": r["seriesId"], "class_id": r["classId"], "cik": str(int(r["cik"])),
                     "kind": _kind(sym, sym in listed), "name": None, "asset": None, "src": "sec_mf"}
    for raw, e in (overrides.get("funds") or {}).items():
        sym = _sym(raw)
        best[sym] = {"series_key": e["series_key"], "class_id": e.get("class_id") or f"X:{sym}", "cik": e.get("cik"),
                     "kind": e["kind"], "name": e.get("name"), "asset": e.get("asset"), "src": "override"}
    return best


PLAIN_SYMBOL = re.compile(r"^[A-Z]{1,5}$")     # a fund's common shares; "GAB-PH" (preferred), "BRK-B" and warrants carry a mark


def nport_filers(conn) -> set[str]:
    """CIKs (no leading zeros) of the registrants whose latest N-PORT carries no series id.

    The holdings loaders key such a filing `C:{cik}`, so the funds table already holds every closed-end fund's positions;
    all that is missing is the ticker that points at them."""
    out = set()
    for (key,) in conn.execute("SELECT series_key FROM funds WHERE series_key LIKE 'C:%'"):
        try:
            out.add(str(int(key[2:])))
        except ValueError:
            pass
    return out


def _interval_class(sym: str, exchange) -> bool:
    """A mutual-fund style share class (five letters ending in X) that trades on no exchange: an interval or tender-offer fund."""
    return not exchange and len(sym) == 5 and sym.endswith("X")


def closed_end(exch: dict, filers: set[str], index: dict[str, dict]) -> dict[str, dict]:
    """ticker -> index row for each closed-end, interval or tender-offer fund found in the exchange file, keyed by its CIK. Pure.

    A registered closed-end fund files N-PORT with no series id, and is in the exchange file, not the mutual-fund file. So a
    row qualifies when its CIK is one of `filers` (see nport_filers): operating companies and BDCs file no N-PORT and are
    never in that set. The series key is `C:{cik}`, the key the holdings loaders gave the filing.

    Left out: a symbol already in `index`; a filer whose `C:{cik}` key an indexed ticker already holds (the unit trusts
    SPY, DIA and MDY); a symbol with a mark in it (preferred shares, share classes, warrants), which is not the fund; and a
    symbol listed under two different filers, which cannot be told apart.

    A fund's preferred shares and notes trade under plain symbols too (OXLC and OXLCM). Of the exchange-traded symbols one
    filer has, only the shortest is taken (the file lists the common shares first, so a tie goes to the earlier row).
    Share classes of an interval fund (five letters ending in X, no exchange) are all kept, as kind `interval`."""
    held = {r["series_key"] for r in index.values()}
    by_filer: dict[str, list[tuple[str, int, str | None, bool]]] = {}
    for pos, r in enumerate(_rows(exch, ["cik", "name", "ticker", "exchange"])):
        sym = _sym(r.get("ticker") or "")
        if not PLAIN_SYMBOL.match(sym) or sym in index or r.get("cik") is None:
            continue
        cik = str(int(r["cik"]))
        if cik not in filers or f"C:{cik}" in held:
            continue
        by_filer.setdefault(cik, []).append((sym, pos, (r.get("name") or "").strip() or None, _interval_class(sym, r.get("exchange"))))
    picked: dict[str, list[tuple[str, str | None, bool]]] = {}        # symbol -> [(cik, name, interval)]
    for cik, rows in by_filer.items():
        listed = sorted((r for r in rows if not r[3]), key=lambda r: (len(r[0]), r[1]))[:1]
        for sym, _, name, interval in [*listed, *(r for r in rows if r[3])]:
            picked.setdefault(sym, []).append((cik, name, interval))
    out = {}
    for sym, owners in picked.items():
        if len({o[0] for o in owners}) != 1:
            continue
        cik, name, interval = owners[0]
        out[sym] = {"series_key": f"C:{cik}", "class_id": f"X:{sym}", "cik": cik, "kind": "interval" if interval else "cef",
                    "name": name, "asset": None, "src": "sec_cef"}
    return out


def _load_overrides() -> dict:
    return json.loads((ROOT / "data" / "overrides.json").read_text(encoding="utf-8"))


def refresh(conn) -> int:
    """Fetch both SEC files and replace the `tickers` table in one transaction; returns the row count.

    Both fetches finish before the table is touched, so a failed fetch leaves the old rows alone.
    Closed-end funds come from the holdings already stored (nport_filers), so this runs after the holdings steps.
    A ticker keeps its stored name when the new row has none (and the ticker is still the same series).
    """
    mf = net.get_json(MF_URL)
    exch = net.get_json(EXCH_URL)
    index = build_index(mf, exch, _load_overrides())
    index.update(closed_end(exch, nport_filers(conn), index))
    with store.transaction(conn):
        old = {t: (s, n) for t, s, n in conn.execute("SELECT ticker, series_key, name FROM tickers")}
        conn.execute("DELETE FROM tickers")
        for t, row in index.items():
            name = row.get("name")
            if name is None and t in old and old[t][0] == row["series_key"]:
                name = old[t][1]
            conn.execute("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, name, asset, src) VALUES (?,?,?,?,?,?,?,?)",
                         (t, row["series_key"], row["class_id"], row.get("cik"), row["kind"], name, row.get("asset"), row.get("src")))
    return len(index)
