import io
import json
import zipfile
from datetime import date, timedelta

import pytest

from pipeline import classify, net, store, style
from pipeline.style import factor_table, merge_facts, size_bands, styles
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


def test_thirds_are_counted_in_companies_not_weight():
    keys = [f"k{i}" for i in range(9)]
    table = {k: rising_factors(i) for i, k in enumerate(keys)}   # higher i: more growth, less value
    assert [styles(table, {k: "L" for k in keys})[k] for k in keys] == ["V"] * 3 + ["B"] * 3 + ["G"] * 3


def test_an_uneven_band_gives_the_middle_the_odd_one():
    keys = [f"k{i}" for i in range(4)]
    table = {k: rising_factors(i) for i, k in enumerate(keys)}
    assert [styles(table, {k: "L" for k in keys})[k] for k in keys] == ["V", "B", "B", "G"]


def test_each_band_is_split_on_its_own_and_a_band_may_be_empty_or_hold_one():
    table = {"a": rising_factors(0), "b": rising_factors(9), "c": rising_factors(9)}
    assert styles(table, {"a": "L", "b": "L", "c": "M", "none": "S"}) == {"a": "V", "b": "G", "c": "B"}
    assert styles({}, {}) == {}


def test_equal_scores_are_ordered_by_key():
    table = {k: rising_factors(3) for k in ("z", "x", "y")}
    assert styles(table, {k: "L" for k in table}) == {"x": "V", "y": "B", "z": "G"}


def test_too_few_factors_no_style():
    got = styles({"x": {"ep": .05}}, {"x": "L"})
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


def test_a_new_holding_company_keeps_its_predecessors_history():
    old, new = facts_with_eps([1.0, 1.0, 1.0, 8.0]), {"facts": {}}
    assert factor_table(merge_facts(new, old), price=50.0)["g_eps"] == pytest.approx(1.0)


def test_merged_facts_join_rows_tag_by_tag_and_the_new_filer_wins_a_tie():
    old = full_facts([1, 1, 1, 2], [10] * 4, [10] * 4, [10] * 4, 5)
    new = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": [_flow("2026-09-26", 4.0)]}}},
                     "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [_inst("2026-11-20", 8)]}}}}}
    before = json.dumps([new, old])
    t = factor_table(merge_facts(new, old), price=10.0)
    assert t["ep"] == pytest.approx(0.4)                      # same period, same filing date: the new filer's figure
    assert t["g_eps"] == pytest.approx(4.0 ** (1 / 3) - 1)    # the first year comes from the predecessor
    assert t["sp"] == pytest.approx(10 / 8 / 10.0)            # revenue only the predecessor has; the newer share count
    assert json.dumps([new, old]) == before                   # neither input is changed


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
    for lei, cik in zip(LEIS, ["1", "2", "3", None, None]):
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
    assert rows[LEIS[2]][1] is None and rows[LEIS[3]] == (None, None)   # no 10-K in the facts: size only; short: untouched
    assert rows[LEIS[4]] == ("L", None)                                 # non-US: size only, from its own universe
    assert store.get_meta(conn, "style_month") == "2026-12"
    assert not list((tmp_path / "tmp").glob("*.zip"))
    assert out["us_names"] == 3 and len(calls) == 1
    assert "unstyled" in out
    assert out["unstyled"] == [[None, "3", 0, 0]]                       # the M name with no 10-K facts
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


def test_unstyled_lists_the_largest_large_and_mid_names_with_their_factor_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(net, "download", _fake_download([]))
    conn = _db(tmp_path)
    conn.execute("DELETE FROM positions WHERE series_key = 'S_US'")
    for i in range(40):                                  # equal-ish weights, largest first: the first 36 are L or M
        conn.execute("INSERT INTO positions(series_key,n,name,lei,pct,value_usd,balance,unit,asset_cat) "
                     "VALUES ('S_US',?,?,?,?,100,10,'NS','EC')", (i, f"N{i}", f"K{i:019d}", 1 - i / 1000))
        conn.execute("INSERT INTO securities(key, name, ticker, cik) VALUES (?,?,?,'2')", (f"K{i:019d}", f"N{i}", f"T{i}"))
    conn.execute("UPDATE securities SET cik = '7' WHERE ticker = 'T0'")          # no member in the zip
    conn.execute("UPDATE securities SET cik = NULL WHERE ticker = 'T1'")
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert out["unstyled"] == [["T0", "7", 0, 0], ["T1", None, 0, 0]]            # a styled name is never listed
    conn.execute("UPDATE securities SET cik = '7' WHERE cik = '2' AND ticker != 'T2'")
    store.delete_meta(conn, "style_month")
    got = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 20))
    assert "waiting" not in got
    assert [r[0] for r in got["unstyled"][:3]] == ["T0", "T1", "T3"] and len(got["unstyled"]) == 25


def test_refresh_reads_a_new_holding_companys_history_from_its_predecessor(tmp_path, monkeypatch):
    def fake(url, dest, **kw):
        with zipfile.ZipFile(dest, "w") as z:            # the new filer has no facts of its own yet
            z.writestr("CIK0000034088.json", json.dumps(full_facts([4, 4, 4, 4.5], [40] * 4, [8] * 4, [5] * 4, 10)))
        return dest.stat().st_size
    monkeypatch.setattr(net, "download", fake)
    conn = _db(tmp_path)
    conn.execute("UPDATE securities SET cik = '2115436' WHERE key = ?", (LEIS[0],))
    style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert conn.execute("SELECT style FROM securities WHERE key = ?", (LEIS[0],)).fetchone() == ("B",)


def test_a_predecessor_missing_from_the_zip_leaves_only_the_style_out(tmp_path, monkeypatch):
    def fake(url, dest, **kw):
        with zipfile.ZipFile(dest, "w") as z:            # one year from the new filer, nothing from the old one
            z.writestr("CIK0002115436.json", json.dumps(full_facts([4.5], [45], [9], [6], 10)))
        return dest.stat().st_size
    monkeypatch.setattr(net, "download", fake)
    conn = _db(tmp_path)
    conn.execute("UPDATE securities SET cik = '2115436' WHERE key = ?", (LEIS[0],))
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert out["ok"] is True
    assert conn.execute("SELECT size, style FROM securities WHERE key = ?", (LEIS[0],)).fetchone() == ("L", None)

def test_the_method_change_redoes_this_month():
    assert style.STYLE_KEYS == "3"


# ---- waiting for identifiers (final review) ---------------------------------

def _held(conn, series, n, isin):
    conn.execute("INSERT INTO positions(series_key,n,name,isin,pct,value_usd,balance,unit,asset_cat) VALUES (?,?,?,?,0.01,100,10,'NS','EC')",
                 (series, n, f"Held {n}", isin))


def test_refresh_waits_while_an_identifier_vti_holds_is_unmapped(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(net, "download", _fake_download(calls))
    conn = _db(tmp_path)
    _held(conn, "S_US", 5, "US9999999999")
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert out["ok"] is True and "1 identifiers" in out["waiting"] and not calls
    assert store.get_meta(conn, "style_month") is None                       # the month is not locked in
    assert conn.execute("SELECT COUNT(*) FROM securities WHERE size IS NOT NULL").fetchone()[0] == 0
    conn.execute("INSERT INTO idmap(id, figi, ticker, name, mapped) VALUES ('US9999999999', 'BBGX', 'HLD', 'Held', '2026-12-19')")
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 20))   # tomorrow, mapped
    assert "waiting" not in out and store.get_meta(conn, "style_month") == "2026-12" and len(calls) == 1


def test_an_identifier_held_elsewhere_does_not_hold_style_back(tmp_path, monkeypatch):
    monkeypatch.setattr(net, "download", _fake_download([]))
    conn = _db(tmp_path)
    _held(conn, "S_OTHER", 1, "US8888888888")       # OpenFIGI never answers this one; no stock fund VTI/VXUS holds it
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert "waiting" not in out and store.get_meta(conn, "style_month") == "2026-12"


def test_a_wait_of_more_than_seven_days_warns_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(net, "download", _fake_download([]))
    conn = _db(tmp_path)
    _held(conn, "S_US", 5, "US9999999999")
    for day in (12, 15, 19):                        # 7 days on is not yet "more than 7"
        style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, day))
    assert "::warning::" not in capsys.readouterr().out
    style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 20))
    assert "::warning::style: waiting since 2026-12-12: OpenFIGI still has 1" in capsys.readouterr().out
    style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 21))
    assert "::warning::" not in capsys.readouterr().out                      # once, not every day
    conn.execute("INSERT INTO idmap(id, figi, ticker, name, mapped) VALUES ('US9999999999', 'BBGX', 'HLD', 'Held', '2026-12-21')")
    style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 22))
    assert store.get_meta(conn, "style_waiting_since") == "" and store.get_meta(conn, "style_warned") == ""


def test_refresh_waits_until_ninety_percent_of_vtis_weight_has_a_cik(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(net, "download", _fake_download(calls))
    conn = _db(tmp_path)
    conn.execute("UPDATE securities SET cik = NULL WHERE key = ?", (LEIS[1],))   # 0.79 of 0.99 weight is left: 80%
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert out["ok"] is True and "80%" in out["waiting"] and not calls
    assert store.get_meta(conn, "style_month") is None
    conn.execute("UPDATE securities SET cik = '2' WHERE key = ?", (LEIS[1],))
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 20))
    assert "waiting" not in out and store.get_meta(conn, "style_month") == "2026-12"


# ---- size and style under the key the rollup reads ----------------------------------------
# Securities rows come from classify.build_securities, as in a build: no row is put in by hand under a key it never makes.

STRAY_LEI = "549300STRAYLEI000099"


def _alpha(conn, monkeypatch, vti_lei, other_leis, ciks=None):
    """VTI's biggest holding (Alpha) filed under `vti_lei` (None: no LEI); other funds hold the same FIGI under `other_leis`."""
    conn.execute("UPDATE positions SET lei = ?, isin = 'US1111111111' WHERE series_key = 'S_US' AND n = 1", (vti_lei,))
    conn.execute("INSERT INTO idmap(id, figi, ticker, name) VALUES ('US1111111111', 'BBGALPHA1', 'ALP', 'Alpha Co')")
    for i, lei in enumerate(other_leis, start=1):
        conn.execute("INSERT INTO positions(series_key, n, name, lei, isin, pct, asset_cat) VALUES (?, 1, 'Alpha', ?, ?, 0.1, 'EC')",
                     (f"S_OTHER{i}", lei, f"US22222222{i:02d}"))
        conn.execute("INSERT INTO idmap(id, figi, ticker, name) VALUES (?, 'BBGALPHA1', 'ALP', 'Alpha Co')", (f"US22222222{i:02d}",))
    monkeypatch.setattr(net, "get_json", lambda *a, **k: ciks or {})
    classify.build_securities(conn)


@pytest.mark.parametrize("vti_lei", [None, STRAY_LEI])
def test_a_remapped_vti_position_is_sized_and_counts_toward_cik_coverage(tmp_path, monkeypatch, vti_lei):
    monkeypatch.setattr(net, "download", _fake_download([]))
    conn = _db(tmp_path)
    _alpha(conn, monkeypatch, vti_lei, [LEIS[0]] * 3)                  # three registrants tie the FIGI to LEIS[0]
    keys = {k for (k,) in conn.execute("SELECT key FROM securities")}
    assert "N:ALPHA" not in keys and STRAY_LEI not in keys              # the rollup and the securities table read LEIS[0]
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    assert out.get("ok") and not out.get("waiting"), out                # its 60% of VTI has LEIS[0]'s CIK
    assert out["us_names"] == 3
    rows = {k: (s, st) for k, s, st in conn.execute("SELECT key, size, style FROM securities")}
    assert rows[LEIS[0]] == ("L", "V")


def test_a_figi_two_leis_claim_is_not_reconciled(tmp_path, monkeypatch):
    monkeypatch.setattr(net, "download", _fake_download([]))
    conn = _db(tmp_path)
    _alpha(conn, monkeypatch, None, [LEIS[0], LEIS[3]], ciks={"0": {"ticker": "ALP", "cik_str": 1}})
    assert conn.execute("SELECT cik FROM securities WHERE key = 'N:ALPHA'").fetchone() == ("1",)   # its CIK by ticker
    style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 19))
    rows = {k: (s, st) for k, s, st in conn.execute("SELECT key, size, style FROM securities")}
    assert rows["N:ALPHA"] == ("L", "V") and rows[LEIS[0]] == (None, None)


def test_a_change_in_how_positions_are_keyed_redoes_this_month_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(net, "download", _fake_download(calls))
    conn = _db(tmp_path)
    store.set_meta(conn, "style_month", "2026-12")                    # built this month under the old keys
    out = style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 20))
    assert not out.get("skipped") and len(calls) == 1
    assert store.get_meta(conn, "style_keys") == style.STYLE_KEYS and store.get_meta(conn, "style_month") == "2026-12"
    assert style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 21)).get("skipped") and len(calls) == 1
    store.set_meta(conn, "style_keys", "1")                            # an older marker: once more
    assert not style.refresh(conn, tmp_dir=tmp_path / "tmp", today=date(2026, 12, 22)).get("skipped") and len(calls) == 2
