"""The pipeline's working state: one SQLite file, written only in whole transactions."""
from __future__ import annotations

import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tickers(ticker TEXT PRIMARY KEY, series_key TEXT, class_id TEXT, cik TEXT, kind TEXT, name TEXT, asset TEXT, src TEXT);
CREATE TABLE IF NOT EXISTS fees(class_id TEXT PRIMARY KEY, gross REAL, net REAL, waiver REAL, waiver_end TEXT, b12 REAL, aff REAL,
  front_load REAL, deferred_load REAL, turnover REAL, ex10 REAL, int_borrow REAL, filed TEXT, url TEXT, src TEXT);
CREATE TABLE IF NOT EXISTS returns(class_id TEXT, years INTEGER, before_tax REAL, after_dist REAL, filed TEXT, PRIMARY KEY(class_id, years));
CREATE TABLE IF NOT EXISTS filings(accession TEXT PRIMARY KEY, series_key TEXT, cik TEXT, report_date TEXT, filed TEXT, form TEXT);
CREATE TABLE IF NOT EXISTS funds(series_key TEXT PRIMARY KEY, name TEXT, lei TEXT, net_assets REAL, report_date TEXT, filed TEXT,
  form TEXT, accession TEXT, url TEXT, dur REAL, ig REAL);
CREATE TABLE IF NOT EXISTS positions(series_key TEXT, n INTEGER, name TEXT, title TEXT, lei TEXT, cusip TEXT, isin TEXT, ticker TEXT,
  pct REAL, value_usd REAL, balance REAL, unit TEXT, asset_cat TEXT, issuer_cat TEXT, country TEXT, deriv_cat TEXT, PRIMARY KEY(series_key, n));
CREATE TABLE IF NOT EXISTS idmap(id TEXT PRIMARY KEY, figi TEXT, ticker TEXT, name TEXT, exch TEXT, market_sector TEXT, sec_type TEXT, mapped TEXT);
CREATE TABLE IF NOT EXISTS securities(key TEXT PRIMARY KEY, name TEXT, ticker TEXT, figi TEXT, lei TEXT, cik TEXT, sic TEXT, sector TEXT,
  country TEXT, region TEXT, size TEXT, style TEXT, wikidata_checked TEXT);
-- every ticker a held company's stock positions map to (OpenFIGI), the country of that market (NULL: not known) and how
-- many registrants hold it; internal, never published; rebuilt by classify.build_securities
CREATE TABLE IF NOT EXISTS listings(key TEXT, ticker TEXT, country TEXT, n INTEGER);
CREATE TABLE IF NOT EXISTS fresh(series_key TEXT PRIMARY KEY, asof TEXT, url TEXT, n INTEGER, payload TEXT, checked TEXT, accepted INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS gleif(lei TEXT PRIMARY KEY, country TEXT, checked TEXT);
CREATE TABLE IF NOT EXISTS wikidata(key TEXT PRIMARY KEY, sector TEXT, checked TEXT);
CREATE TABLE IF NOT EXISTS yields(class_id TEXT PRIMARY KEY, ticker TEXT, ttm_yield REAL, asof TEXT, checked TEXT,
  method INTEGER);
"""

FUND_COLS = ("series_key", "name", "lei", "net_assets", "report_date", "filed", "form", "accession", "url", "dur", "ig")
POSITION_COLS = ("n", "name", "title", "lei", "cusip", "isin", "ticker", "pct", "value_usd", "balance", "unit",
                 "asset_cat", "issuer_cat", "country", "deriv_cat")


def connect(path: str = "state/library.db") -> sqlite3.Connection:
    """Open (and create, if absent) the state database.

    The connection is in autocommit mode: a write is atomic only when it goes through
    `transaction()` (or a helper here that uses it).
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(yields)")}
    for column, kind in (("checked", "TEXT"), ("method", "INTEGER")):
        if column not in have:
            conn.execute(f"ALTER TABLE yields ADD COLUMN {column} {kind}")
    return conn


class transaction:
    """`with store.transaction(conn):` runs its block as one write; any exception rolls the whole block back."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def delete_meta(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (key,))


def replace_fund(conn: sqlite3.Connection, fund: dict, positions: list[dict]) -> bool:
    """Replace a fund row and all of its positions in one transaction. True if it wrote.

    Refuses (False, nothing changed) when `positions` is empty but the stored fund has
    positions and the incoming report date is not newer: a filing that parsed empty must
    never wipe the last good holdings.
    """
    key = fund["series_key"]
    with transaction(conn):
        if not positions:
            stored = conn.execute("SELECT report_date FROM funds WHERE series_key = ?", (key,)).fetchone()
            has_rows = conn.execute("SELECT 1 FROM positions WHERE series_key = ? LIMIT 1", (key,)).fetchone()
            if has_rows:
                new, old = fund.get("report_date"), (stored[0] if stored else None)
                if not (new and old and new > old):
                    return False
        conn.execute("DELETE FROM positions WHERE series_key = ?", (key,))
        conn.execute(f"INSERT OR REPLACE INTO funds({', '.join(FUND_COLS)}) VALUES ({', '.join('?' * len(FUND_COLS))})",
                     [fund.get(c) for c in FUND_COLS])
        conn.executemany(
            f"INSERT INTO positions(series_key, {', '.join(POSITION_COLS)}) VALUES (?, {', '.join('?' * len(POSITION_COLS))})",
            [[key] + [p.get(c) for c in POSITION_COLS] for p in positions])
    return True
