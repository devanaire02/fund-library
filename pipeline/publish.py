"""Turn the state database into the static site (schema 1): manifest, tickers, fees, tax, one h/ file per fund.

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
from datetime import date, datetime, timezone
from pathlib import Path

from pipeline import rollup, taxdata

log = logging.getLogger(__name__)

SCHEMA = 1
ATTRIBUTION = "Some ETF holdings: TickerInside (tickerinside.com), CC BY 4.0"
FEE_KEYS = (("g", "gross"), ("n", "net"), ("wv", "waiver"), ("we", "waiver_end"), ("b1", "b12"), ("af", "aff"),
            ("fl", "front_load"), ("dl", "deferred_load"), ("to", "turnover"), ("x10", "ex10"), ("ib", "int_borrow"),
            ("d", "filed"), ("url", "url"), ("src", "src"))
# our own id shapes: series, class, X:/U:/C: keys, FIGI, LEI. A window of one of these can equal a CUSIP by chance,
# so they are compared whole instead of scanned. Each shape is too short or too fixed to hold a CUSIP as free text.
_X = r"X:[A-Z][A-Z0-9.\-]{0,7}"
_OWN = re.compile(rf"(?:[SC]\d{{9}}|C:\d{{1,8}}|{_X}|U:(?:S\d{{9}}|C:\d{{1,8}}|{_X}):\d{{1,6}}|BBG[A-Z0-9]{{9}})")
_LEI = re.compile(r"[A-Z0-9]{18}\d{2}")


def _lei_ok(v: str) -> bool:
    """ISO 17442: letters become 10..35 and the whole number mod 97 is 1."""
    return bool(_LEI.fullmatch(v)) and int("".join(str(int(c, 36)) for c in v)) % 97 == 1


_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
_CUSIP_VALUES = {**{str(d): d for d in range(10)}, **{chr(65 + i): 10 + i for i in range(26)}, "*": 36, "@": 37, "#": 38}


def _cusip_ok(v: str) -> bool:
    """A real CUSIP: nine characters whose last digit is the modulus-10 "double-add-double" check of the first eight."""
    if len(v) != 9 or not v[8].isdigit() or any(c not in _CUSIP_VALUES for c in v[:8]):
        return False
    total = 0
    for i, c in enumerate(v[:8]):
        n = _CUSIP_VALUES[c] * (2 if i % 2 else 1)
        total += n // 10 + n % 10
    return (10 - total % 10) % 10 == int(v[8])


def _isin_ok(v: str) -> bool:
    """A real ISIN: two letters, nine letters or digits and a digit, passing the Luhn check once letters become 10..35."""
    if not _ISIN.fullmatch(v):
        return False
    digits = "".join(str(int(c, 36)) for c in v)
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (2 if i % 2 else 1)
        total += n // 10 + n % 10
    return total % 10 == 0


_RUN = re.compile(r"\S{9,}")      # only a stretch of 9+ characters can hold a CUSIP, so most names skip the window scan


def file_name(series_key: str) -> str:
    return "h/" + series_key.replace(":", "_") + ".json"


class Banned:
    """Every CUSIP and ISIN in `positions` (and the CUSIP inside a US/CA ISIN), looked up by 9- and 12-character window."""

    def __init__(self, conn):
        self.nine: set[str] = set()
        self.twelve: set[str] = set()
        for cusip, isin in conn.execute("SELECT DISTINCT cusip, isin FROM positions WHERE cusip IS NOT NULL OR isin IS NOT NULL"):
            # only a value that is a real identifier is banned: an ordinary nine- or twelve-letter word that landed in an
            # identifier column would otherwise drop every fund whose name contains it
            for v in (cusip, isin):
                v = (v or "").strip().upper()
                if _cusip_ok(v):
                    self.nine.add(v)
                elif _isin_ok(v):
                    self.twelve.add(v)
            isin = (isin or "").strip().upper()
            if _isin_ok(isin) and isin[:2] in ("US", "CA"):
                self.nine.add(isin[2:11])

    def in_text(self, text: str) -> bool:
        if _OWN.fullmatch(text) or _lei_ok(text):
            return text.upper() in self.nine or text.upper() in self.twelve
        for run in _RUN.findall(text.upper()):
            n = len(run)
            if self.nine and any(run[i:i + 9] in self.nine for i in range(n - 8)):
                return True
            if self.twelve and n >= 12 and any(run[i:i + 12] in self.twelve for i in range(n - 11)):
                return True
        return False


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
    for t, s, c, k, n, asset in conn.execute(
            "SELECT t.ticker, t.series_key, t.class_id, t.kind, COALESCE(t.name, f.name), t.asset FROM tickers t "
            "LEFT JOIN funds f ON f.series_key = t.series_key ORDER BY t.ticker"):
        row = {"s": s, "c": c, "k": k, "n": n, "asset": asset}
        out[t] = {a: b for a, b in row.items() if b is not None}
    return out


def _fees(conn) -> dict:
    cols = ", ".join(c for _, c in FEE_KEYS)
    return {r[0]: dict(zip((a for a, _ in FEE_KEYS), r[1:]))
            for r in conn.execute(f"SELECT class_id, {cols} FROM fees ORDER BY class_id")}


def _index(built: str) -> str:
    text = ("The A.A.I. fund library: fund holdings, costs and tax inputs for client-education tools, rebuilt each day from "
            "SEC filings (N-PORT holdings, prospectus fee and return data, company facts), with identifier mapping from "
            "OpenFIGI, headquarters country from GLEIF and Wikidata, and trailing yields calculated from Tiingo prices. "
            f"Built {built}. {ATTRIBUTION}. The files are manifest.json, tickers.json, fees.json, tax.json and h/.")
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
    docs = {"tickers": _tickers(conn), "fees": _fees(conn), "tax": taxdata.doc(conn)}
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
    for key, doc in rollup.all_funds(conn, today):
        try:
            check(doc, banned)
            body = _dump(doc)
        except ValueError as e:
            dropped += 1
            log.warning("h/%s dropped: %s", key, e)
            continue
        (out / file_name(key)).write_text(body, encoding="utf-8")
        funds += 1
    for name, doc in docs.items():
        (out / f"{name}.json").write_text(_dump(doc), encoding="utf-8")
    (out / "index.html").write_text(_index(built), encoding="utf-8")
    manifest["counts"] = {"tickers": len(docs["tickers"]), "funds": funds, "fees": len(docs["fees"]),
                          "securities": conn.execute("SELECT count(*) FROM securities").fetchone()[0], "dropped": dropped}
    (out / "manifest.json").write_text(_dump(manifest), encoding="utf-8")
    return manifest
