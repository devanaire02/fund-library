import io
import json
import zipfile
from datetime import date, timedelta

import pytest

from pipeline import net, store, style
from pipeline.style import factor_table, size_bands, styles
from tests.helpers import load


def _flow(end, val, days=364, form="10-K", fp="FY", filed=None):
    e = date.fromisoformat(end)
    return {"start": (e - timedelta(days=days)).isoformat(), "end": end, "val": val,
            "form": form, "fp": fp, "filed": filed or (e + timedelta(days=40)).isoformat()}


def _inst(end, val, form="10-K", fp="FY", filed=None):
    e = date.fromisoformat(end)
    return {"end": end, "val": val, "form": form, "fp": fp, "filed": filed or (e + timedelta(days=40)).isoformat()}


def _ends(n):
    return [f"{2026 - i}-09-26" for i in range(n)][::-1]  # oldest first


def facts_with_eps(vals, tag="EarningsPerShareDiluted"):
    rows = [_flow(end, v) for end, v in zip(_ends(len(vals)), vals)]
    return {"facts": {"us-gaap": {tag: {"units": {"USD/shares": rows}}}}}


def full_facts(eps, rev, equity, ocf, shares, dps=None):
    """Four fiscal years, oldest first, for every factor input."""
    ends = _ends(4)
    us = {
        "EarningsPerShareDiluted": {"units": {"USD/shares": [_flow(e, v) for e, v in zip(ends, eps)]}},
        "Revenues": {"units": {"USD": [_flow(e, v) for e, v in zip(ends, rev)]}},
        "StockholdersEquity": {"units": {"USD": [_inst(e, v) for e, v in zip(ends, equity)]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [_flow(e, v) for e, v in zip(ends, ocf)]}},
    }
    if dps is not None:
        us["CommonStockDividendsPerShareDeclared"] = {"units": {"USD/shares": [_flow(e, v) for e, v in zip(ends, dps)]}}
    return {"facts": {"us-gaap": us, "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [_inst("2026-10-20", shares)]}}}}}


def rising_factors(i):
    value = 1 - i / 10
    g = i / 10
    return {"ep": value, "bp": value, "sp": value, "cfp": value, "dp": value,
            "g_eps": g, "g_rev": g, "g_cf": g, "g_bv": g}


def test_size_bands():
    w = {"a": .50, "b": .15, "c": .10, "d": .10, "e": .10, "f": .05}
    assert size_bands(w) == {"a": "L", "b": "L", "c": "L", "d": "M", "e": "M", "f": "S"}


def test_size_bands_ignores_non_positive():
    assert size_bands({"a": 1.0, "short": -0.2, "zero": 0.0}) == {"a": "L"}


def test_factor_table_aapl():
    t = factor_table(load("companyfacts_aapl.json"), price=200.0)
    assert 0 < t["ep"] < 0.1 and t["sp"] > 0 and t["g_rev"] is not None


def test_negative_base_growth_is_none():
    assert factor_table(facts_with_eps([-1.0, 0.5, 1.0, 2.0]), price=50.0)["g_eps"] is None


def test_growth_is_three_year_cagr():
    t = factor_table(facts_with_eps([1.0, 1.0, 1.0, 8.0]), price=50.0)
    assert t["g_eps"] == pytest.approx(1.0)       # 8x over 3 years: doubling a year


def test_styles_split_into_thirds():
    keys = [f"k{i}" for i in range(9)]
    table = {k: rising_factors(i) for i, k in enumerate(keys)}   # higher i: more growth, less value
    got = styles(table, {k: "L" for k in keys}, {k: 1 / 9 for k in keys})
    assert [got[k] for k in keys] == ["V"] * 3 + ["B"] * 3 + ["G"] * 3


def test_too_few_factors_no_style():
    got = styles({"x": {"ep": .05}}, {"x": "L"}, {"x": 1.0})
    assert "x" not in got


def test_annual_selection_ignores_quarters_and_dedupes_restatements():
    facts = facts_with_eps([1.0, 2.0, 3.0, 4.0])
    rows = facts["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"]["USD/shares"]
    rows.append(_flow("2026-09-26", 6.0, filed="2027-02-01"))                 # restated latest year, filed later
    rows.append(_flow("2026-12-26", 99.0, days=91, form="10-Q", fp="Q1"))      # a newer quarter: ignored
    rows.append(_flow("2026-12-26", 77.0, days=91, form="10-K", fp="FY"))      # a short span tagged FY: ignored
    t = factor_table(facts, price=100.0)
    assert t["ep"] == pytest.approx(0.06)
    assert t["g_eps"] == pytest.approx((6.0 / 1.0) ** (1 / 3) - 1)


def test_revenue_uses_tag_with_newest_year():
    facts = full_facts([1] * 4, [10] * 4, [10] * 4, [10] * 4, 1)
    us = facts["facts"]["us-gaap"]
    us["Revenues"]["units"]["USD"] = [_flow("2018-09-26", 5)]               # stale tag
    us["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": [_flow(e, 100) for e in _ends(4)]}}
    assert factor_table(facts, price=10.0)["sp"] == pytest.approx(100 / 1 / 10.0)


def test_shares_fall_back_to_weighted_diluted():
    facts = full_facts([1] * 4, [100] * 4, [50] * 4, [20] * 4, 1)
    del facts["facts"]["dei"]
    facts["facts"]["us-gaap"]["WeightedAverageNumberOfDilutedSharesOutstanding"] = {
        "units": {"shares": [_flow(e, 10.0) for e in _ends(4)]}}
    t = factor_table(facts, price=5.0)
    assert t["sp"] == pytest.approx(100 / 10 / 5)
    assert t["bp"] == pytest.approx(50 / 10 / 5)
    assert t["cfp"] == pytest.approx(20 / 10 / 5)


def test_no_shares_means_per_share_factors_none():
    facts = full_facts([1] * 4, [100] * 4, [50] * 4, [20] * 4, 1)
    del facts["facts"]["dei"]
    t = factor_table(facts, price=5.0)
    assert t["bp"] is None and t["sp"] is None and t["cfp"] is None and t["ep"] is not None


def test_bad_price_gives_none_not_zero():
    t = factor_table(full_facts([1] * 4, [100] * 4, [50] * 4, [20] * 4, 10), price=0.0)
    assert all(t[k] is None for k in ("ep", "bp", "sp", "cfp", "dp"))


# ---- refresh ----------------------------------------------------------------

LEIS = ["AAAAAAAAAAAAAAAAAA01", "BBBBBBBBBBBBBBBBBB02", "CCCCCCCCCCCCCCCCCC03", "DDDDDDDDDDDDDDDDDD04", "EEEEEEEEEEEEEEEEEE05"]


def _db(tmp_path):
    conn = store.connect(str(tmp_path / "lib.db"))
    conn.execute("INSERT INTO tickers(ticker, series_key) VALUES ('VTI','S_US'),('VXUS','S_XUS')")

    def pos(series, n, lei, pct, value, bal, unit="NS", cat="EC"):
        conn.execute("INSERT INTO positions(series_key,n,name,lei,pct,value_usd,balance,unit,asset_cat) VALUES (?,?,?,?,?,?,?,?,?)",
                     (series, n, f"Name {n}", lei, pct, value, bal, unit, cat))

    pos("S_US", 1, LEIS[0], 0.60, 20000, 100)      # price 200
    pos("S_US", 2, LEIS[1], 0.20, 5000, 100)
    pos("S_US", 3, LEIS[2], 0.19, 1000, 100)
    pos("S_US", 4, LEIS[3], -0.05, 1, 1, cat="DE")  # a short derivative: never counted
    pos("S_XUS", 1, LEIS[4], 0.60, 900, 10)
    for lei, cik in zip(LEIS, ["1", "2", None, None, None]):
        conn.execute("INSERT INTO securities(key, name, cik) VALUES (?,?,?)", (lei, lei, cik))
    return conn


def _fake_download(calls):
    def fake(url, dest, **kw):
        calls.append(url)
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr("CIK0000000001.json", json.dumps(full_facts([4, 4, 4, 4.5], [40, 40, 40, 45], [8, 8, 8, 9], [5, 5, 5, 6], 10, [0.5] * 4)))
            z.writestr("CIK0000000002.json", json.dumps(full_facts([0.1, 0.2, 0.5, 1], [10, 20, 30, 40], [1, 2, 3, 4], [1, 2, 3, 4], 10, [0.1] * 4)))
            z.writestr("CIK0000000099.json", "{}")
        return dest.stat().st_size
    return fake


def test_refresh_writes_size_and_style_and_skips_second_call(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(net, "download", _fake_download(calls))
    conn = _db(tmp_path)
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    rows = {k: (s, st) for k, s, st in conn.execute("SELECT key, size, style FROM securities")}
    assert rows[LEIS[0]][0] == "L" and rows[LEIS[1]][0] == "L" and rows[LEIS[2]][0] in ("M", "S")
    assert rows[LEIS[0]][1] == "V" and rows[LEIS[1]][1] == "G"          # cheap and slow vs pricey and fast
    assert rows[LEIS[2]][1] is None and rows[LEIS[3]] == (None, None)   # no cik: size only; short: untouched
    assert rows[LEIS[4]] == ("L", None)                                 # non-US: size only, from its own universe
    assert store.get_meta(conn, "style_month") == "2026-12"
    assert not list((tmp_path / "tmp").glob("*.zip"))
    assert out["us_names"] == 3 and len(calls) == 1
    again = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 28))
    assert again.get("skipped") and len(calls) == 1


def test_refresh_without_vti_writes_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(net, "download", _fake_download(calls))
    conn = _db(tmp_path)
    conn.execute("DELETE FROM positions WHERE series_key = 'S_US'")
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert out.get("ok") is False and not calls
    assert store.get_meta(conn, "style_month") is None
    assert conn.execute("SELECT COUNT(*) FROM securities WHERE size IS NOT NULL").fetchone()[0] == 0


def test_refresh_failure_leaves_month_unset_and_cleans_up(tmp_path, monkeypatch):
    def boom(url, dest, **kw):
        dest.write_bytes(b"partial")
        raise net.FetchError(500, url)
    monkeypatch.setattr(net, "download", boom)
    conn = _db(tmp_path)
    with pytest.raises(net.FetchError):
        style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert store.get_meta(conn, "style_month") is None
    assert not list((tmp_path / "tmp").glob("*.zip"))


def test_refresh_clears_stale_grid_positions(tmp_path, monkeypatch):
    monkeypatch.setattr(net, "download", _fake_download([]))
    conn = _db(tmp_path)
    conn.execute("INSERT INTO securities(key, name, size, style) VALUES ('GONE','gone','L','G')")
    style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert conn.execute("SELECT size, style FROM securities WHERE key='GONE'").fetchone() == (None, None)


def test_dual_class_share_tie_takes_largest():
    facts = full_facts([1] * 4, [100] * 4, [50] * 4, [20] * 4, 10)
    facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"].append(_inst("2026-10-20", 40))
    assert factor_table(facts, price=5.0)["sp"] == pytest.approx(100 / 40 / 5)
