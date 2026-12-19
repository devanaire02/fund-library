"""Ticker index: ticker -> the fund series and share class to look under."""
from __future__ import annotations

import json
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

    Kind: an override's kind wins; otherwise see _kind. Only symbols in the mutual-fund file (and overrides) are indexed. The exchange file lists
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


def _load_overrides() -> dict:
    return json.loads((ROOT / "data" / "overrides.json").read_text(encoding="utf-8"))


def refresh(conn) -> int:
    """Fetch both SEC files and replace the `tickers` table in one transaction; returns the row count.

    Both fetches finish before the table is touched, so a failed fetch leaves the old rows alone.
    A ticker keeps its stored name when the new row has none (and the ticker is still the same series).
    """
    mf = net.get_json(MF_URL)
    exch = net.get_json(EXCH_URL)
    index = build_index(mf, exch, _load_overrides())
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
