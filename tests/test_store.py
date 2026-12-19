from pipeline import store


def fund(series_key, report_date):
    return {"series_key": series_key, "name": f"Fund {series_key}", "lei": None, "net_assets": 1e9, "report_date": report_date,
            "filed": report_date, "form": "NPORT-P", "accession": f"acc-{series_key}-{report_date}", "url": "https://x", "dur": None, "ig": None}


def pos(n):
    return {"n": n, "name": f"Holding {n}", "title": None, "lei": None, "cusip": None, "isin": None, "ticker": None,
            "pct": 0.01 * n, "value_usd": 1000.0 * n, "balance": None, "unit": None, "asset_cat": "EC", "issuer_cat": "CORP",
            "country": "US", "deriv_cat": None}


def test_replace_fund_replaces_all_rows(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    assert store.replace_fund(c, fund("S1", "2026-06-30"), [pos(1), pos(2), pos(3)])
    assert store.replace_fund(c, fund("S1", "2026-09-30"), [pos(1), pos(2)])
    assert c.execute("select count(*) from positions where series_key='S1'").fetchone()[0] == 2


def test_never_empties_without_newer_filing(tmp_path):    # Review Focus 3
    c = store.connect(str(tmp_path / "t.db"))
    store.replace_fund(c, fund("S1", "2026-09-30"), [pos(1), pos(2)])
    assert store.replace_fund(c, fund("S1", "2026-09-30"), []) is False
    assert c.execute("select count(*) from positions where series_key='S1'").fetchone()[0] == 2


def test_empty_older_filing_also_refused(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    store.replace_fund(c, fund("S1", "2026-09-30"), [pos(1)])
    assert store.replace_fund(c, fund("S1", "2026-06-30"), []) is False
    assert c.execute("select report_date from funds where series_key='S1'").fetchone()[0] == "2026-09-30"


def test_empty_newer_filing_is_allowed(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    store.replace_fund(c, fund("S1", "2026-06-30"), [pos(1)])
    assert store.replace_fund(c, fund("S1", "2026-09-30"), []) is True
    assert c.execute("select count(*) from positions where series_key='S1'").fetchone()[0] == 0


def test_first_write_with_no_positions_ok(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    assert store.replace_fund(c, fund("S9", "2026-09-30"), []) is True


def test_failed_write_rolls_back(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    store.replace_fund(c, fund("S1", "2026-06-30"), [pos(1), pos(2)])
    bad = [pos(1), pos(1)]  # duplicate primary key
    try:
        store.replace_fund(c, fund("S1", "2026-09-30"), bad)
    except Exception:
        pass
    assert c.execute("select count(*) from positions where series_key='S1'").fetchone()[0] == 2
    assert c.execute("select report_date from funds where series_key='S1'").fetchone()[0] == "2026-06-30"


def test_meta_roundtrip(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    assert store.get_meta(c, "k") is None
    store.set_meta(c, "k", "v1")
    store.set_meta(c, "k", "v2")
    assert store.get_meta(c, "k") == "v2"


def test_connect_creates_parent_dir_and_is_idempotent(tmp_path):
    p = str(tmp_path / "state" / "library.db")
    store.connect(p).close()
    c = store.connect(p)
    names = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    assert {"meta", "tickers", "fees", "returns", "filings", "funds", "positions", "idmap", "securities", "fresh", "yields"} <= names


def test_connect_adds_checked_column_to_an_old_yields_table(tmp_path):
    import sqlite3
    p = str(tmp_path / "old.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE yields(class_id TEXT PRIMARY KEY, ticker TEXT, ttm_yield REAL, asof TEXT)")
    c.commit()
    c.close()
    conn = store.connect(p)
    assert "checked" in [r[1] for r in conn.execute("PRAGMA table_info(yields)")]
