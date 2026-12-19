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


def test_kind_from_symbol_shape():
    rows = [[1, "S1", "C1", "abc"], [1, "S2", "C2", "ABCD"], [1, "S3", "C3", "ABCDX"],
            [1, "S4", "C4", "ABCXX"], [1, "S5", "C5", "ABCDE"]]
    idx = build_index({"fields": ["cik", "seriesId", "classId", "symbol"], "data": rows}, {"data": []}, {"funds": {}})
    assert [idx[s]["kind"] for s in ("ABC", "ABCD", "ABCDX", "ABCXX", "ABCDE")] == ["etf", "etf", "mf", "mmf", "etf"]


def test_override_kind_wins_over_shape():
    rows = [[1, "S1", "C1", "ABCDX"]]
    ovr = {"funds": {"ABCDX": {"kind": "interval", "series_key": "S1", "class_id": "C1", "src": "x", "checked": "x"}}}
    assert build_index({"fields": ["cik", "seriesId", "classId", "symbol"], "data": rows}, {"data": []}, ovr)["ABCDX"]["kind"] == "interval"


def test_vti_is_etf_without_override():
    assert "VTI" not in OVR["funds"]
    assert build_index(MF, EXCH, OVR)["VTI"]["kind"] == "etf"


def test_qqq_override():
    q = build_index(MF, EXCH, OVR)["QQQ"]
    assert q["kind"] == "etf" and q["series_key"] == "S000101292" and q["class_id"] == "C000271435"


def test_name_dropped_when_ticker_moves_series(tmp_path, monkeypatch):
    c = store.connect(str(tmp_path / "t.db"))
    _stub_fetch(monkeypatch)
    tickers.refresh(c)
    c.execute("update tickers set name='Old', series_key='S_OTHER' where ticker='VTSAX'")
    c.execute("update tickers set name='Kept' where ticker='VTI'")
    tickers.refresh(c)
    assert c.execute("select name from tickers where ticker='VTSAX'").fetchone()[0] is None
    assert c.execute("select name from tickers where ticker='VTI'").fetchone()[0] == "Kept"


def test_exchange_only_companies_are_not_indexed():
    idx = build_index(MF, EXCH, {"funds": {}})
    assert "AAPL" not in idx and "SPY" not in idx          # the exchange file lists every listed company
    assert idx["VTSAX"]["name"] is None and idx["VTSAX"]["class_id"] == "C000007806"


# Funds whose N-PORT carries no series id (checked 2026-12-19: SPY 0001410368-26-123764, DIA 0001410368-26-095867,
# MDY 0000940400-26-047939, CCLFX 0001193125-26-477472). Any other "C:" override is a mistake.
NO_SERIES = {"SPY", "DIA", "MDY", "CCLFX"}


def test_c_series_keys_only_for_funds_with_no_series():
    for t, e in OVR["funds"].items():
        if e["series_key"].startswith("C:"):
            assert t in NO_SERIES, t
            assert e["series_key"] == f"C:{int(e['cik'])}", t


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
    monkeypatch.setattr(tickers, "build_index", lambda *a: {"A": {"series_key": "S", "class_id": "C", "cik": None, "kind": "mf",
                                                                  "name": None, "asset": None, "src": "sec"},
                                                            "B": {"series_key": "S"}})  # B lacks keys -> KeyError mid-write
    with pytest.raises(KeyError):
        tickers.refresh(c)
    assert c.execute("select count(*) from tickers").fetchone()[0] == before
