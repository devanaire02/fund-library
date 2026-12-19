import json

import pytest

from pipeline import net, store, tickers
from pipeline.tickers import build_index
from tests.helpers import load, load_data

MF, EXCH, OVR = load("company_tickers_mf.json"), load("company_tickers_exchange.json"), load_data("overrides.json")


def test_kinds_and_shared_series():
    idx = build_index(MF, EXCH, OVR)
    assert idx["VTI"]["kind"] == "etf" and idx["VTSAX"]["kind"] == "mf" and idx["SPAXX"]["kind"] == "mmf"
    assert idx["VTI"]["series_key"] == idx["VTSAX"]["series_key"]


def test_override_wins():
    idx = build_index(MF, EXCH, OVR)
    assert idx["SPY"]["series_key"] == "C:884394" and idx["SPY"]["class_id"] == "X:SPY" and idx["SPY"]["src"] == "override"
    assert idx["GLD"]["kind"] == "trust" and idx["GLD"]["asset"] == "gold"


def test_duplicate_symbol_is_deterministic():          # Review Focus 2
    rows = [[1, "S000000010", "C000000020", "abcdx"], [2, "S000000011", "C000000021", "ABCDX "]]
    a = build_index({"fields": ["cik", "seriesId", "classId", "symbol"], "data": rows}, {"data": []}, {"funds": {}})
    b = build_index({"fields": ["cik", "seriesId", "classId", "symbol"], "data": rows[::-1]}, {"data": []}, {"funds": {}})
    assert a["ABCDX"]["class_id"] == b["ABCDX"]["class_id"] == "C000000021"


def test_exchange_only_companies_are_not_indexed():
    idx = build_index(MF, EXCH, {"funds": {}})
    assert "AAPL" not in idx and "SPY" not in idx          # the exchange file lists every listed company
    assert idx["VTSAX"]["name"] is None and idx["VTSAX"]["class_id"] == "C000007806"


def test_overrides_are_sourced():
    for t, e in OVR["funds"].items():
        assert e["src"].startswith("https://www.sec.gov/") and e["checked"] == "2026-12-19", t
        assert e["kind"] in {"etf", "mf", "trust", "cef", "interval", "etn", "mmf"}, t
        for k, v in e.get("fees", {}).items():
            if k not in ("turnover", "ex10"):          # ratios are fractions; turnover is a multiple, ex10 dollars
                assert v is None or 0 < v < 0.2, (t, k)
    assert "@" not in json.dumps(OVR)


def _stub_fetch(monkeypatch, mf=MF, exch=EXCH):
    def fake(url, **kw):
        if url.endswith("company_tickers_mf.json"):
            return mf
        if url.endswith("company_tickers_exchange.json"):
            return exch
        raise AssertionError(url)
    monkeypatch.setattr(net, "get_json", fake)


def test_refresh_replaces_table_and_keeps_names(tmp_path, monkeypatch):
    c = store.connect(str(tmp_path / "t.db"))
    _stub_fetch(monkeypatch)
    n = tickers.refresh(c)
    assert n == c.execute("select count(*) from tickers").fetchone()[0] > 10
    c.execute("update tickers set name='Vanguard Total Stock Market' where ticker='VTI'")
    c.execute("insert into tickers(ticker, series_key, class_id, kind) values ('GONE','S1','C1','mf')")
    c.commit()
    tickers.refresh(c)
    assert c.execute("select name from tickers where ticker='VTI'").fetchone()[0] == "Vanguard Total Stock Market"
    assert c.execute("select count(*) from tickers where ticker='GONE'").fetchone()[0] == 0


def test_failed_fetch_leaves_old_rows(tmp_path, monkeypatch):
    c = store.connect(str(tmp_path / "t.db"))
    _stub_fetch(monkeypatch)
    before = tickers.refresh(c)

    def boom(url, **kw):
        if url.endswith("company_tickers_exchange.json"):
            raise net.FetchError(503, url)
        return MF
    monkeypatch.setattr(net, "get_json", boom)
    with pytest.raises(net.FetchError):
        tickers.refresh(c)
    assert c.execute("select count(*) from tickers").fetchone()[0] == before


def test_failure_during_write_rolls_back(tmp_path, monkeypatch):
    c = store.connect(str(tmp_path / "t.db"))
    _stub_fetch(monkeypatch)
    before = tickers.refresh(c)
    bad = {"funds": {"ZZZ": {"kind": "etf", "series_key": "X:ZZZ", "src": "x", "checked": "2026-12-19"}}}
    monkeypatch.setattr(tickers, "_load_overrides", lambda: bad)
    monkeypatch.setattr(tickers, "build_index", lambda *a: {"A": {"series_key": "S", "class_id": "C", "cik": None, "kind": "mf",
                                                                  "name": None, "asset": None, "src": "sec"},
                                                            "B": {"series_key": "S"}})  # B lacks keys -> KeyError mid-write
    with pytest.raises(KeyError):
        tickers.refresh(c)
    assert c.execute("select count(*) from tickers").fetchone()[0] == before
