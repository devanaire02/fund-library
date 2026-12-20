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
        assert e["src"].startswith("https://www.sec.gov/") and e["checked"] in {"2026-12-19", "2026-12-20"}, t
        assert e["kind"] in {"etf", "mf", "trust", "cef", "interval", "etn", "mmf"}, t
        for k, v in e.get("fees", {}).items():
            if k not in ("turnover", "ex10", "waiver_end"):          # ratios are fractions; turnover is a multiple, ex10 dollars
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


# ---- Part A: grantor trusts and commodity pools tagged by hand (checked 2026-12-20 against each sponsor's 10-K or prospectus) ----

# ticker: (asset word, fee as a fraction)
TRUSTS = {
    "GBTC": ("bitcoin", 0.015), "BITB": ("bitcoin", 0.002), "ARKB": ("bitcoin", 0.0021), "TBIT": ("bitcoin", 0.0021),
    "FBTC": ("bitcoin", 0.0025), "HODL": ("bitcoin", 0.002), "BTCO": ("bitcoin", 0.0025), "EZBC": ("bitcoin", 0.0019),
    "BRRR": ("bitcoin", 0.0025), "BTCW": ("bitcoin", 0.0025), "BTC": ("bitcoin", 0.0015), "MSBT": ("bitcoin", 0.0014),
    "IBIT": ("bitcoin", 0.0025),
    "ETHE": ("ether", 0.025), "FETH": ("ether", 0.0025), "ETH": ("ether", 0.0015), "ETHW": ("ether", 0.002),
    "EZET": ("ether", 0.0019), "QETH": ("ether", 0.0025), "ETHV": ("ether", 0.002), "TETH": ("ether", 0.0021),
    "ETHA": ("ether", 0.0025),
    "SLV": ("silver", 0.005), "SIVR": ("silver", 0.0045),
    "PPLT": ("platinum", 0.006), "PLTM": ("platinum", 0.005), "PALL": ("palladium", 0.006),
    "GLD": ("gold", 0.004), "IAU": ("gold", 0.0025), "GLDM": ("gold", 0.001), "SGOL": ("gold", 0.0017),
    "BAR": ("gold", 0.001749), "AAAU": ("gold", 0.0018), "IAUM": ("gold", 0.0009), "OUNZ": ("gold", 0.0025),
    "DBC": ("commodities", 0.0085), "GSG": ("commodities", 0.0075),
    "USO": ("oil", 0.0086), "BNO": ("oil", 0.0115), "DBO": ("oil", 0.0075),
    "UNG": ("natural gas", 0.0117), "DBA": ("agriculture", 0.0085),
}
ASSET_WORDS = {"gold", "silver", "platinum", "palladium", "bitcoin", "ether", "commodities", "oil", "natural gas", "agriculture"}


def test_trusts_carry_the_asset_word_and_the_fee():
    idx = build_index(MF, EXCH, OVR)
    for t, (asset, fee) in TRUSTS.items():
        row = idx[t]
        assert row["kind"] == "trust" and row["asset"] == asset and row["src"] == "override", t
        assert row["series_key"] == f"X:{t}" and row["class_id"] == f"X:{t}", t
        assert OVR["funds"][t]["fees"]["gross"] == pytest.approx(fee), t


def test_trust_asset_words_are_plain_lowercase_from_the_list():
    for t, e in OVR["funds"].items():
        if e["kind"] == "trust":
            assert e["asset"] in ASSET_WORDS, t


def test_trust_overrides_each_name_their_filing():
    for t in TRUSTS:
        e = OVR["funds"][t]
        assert e["src"].startswith(f"https://www.sec.gov/Archives/edgar/data/{int(e['cik'])}/"), t
        assert e["src"].endswith((".htm", ".html")) and e["name"], t


def test_a_fee_waiver_is_recorded_with_its_end_date():
    for t in ("SIVR", "IAUM"):
        f = OVR["funds"][t]["fees"]
        assert f["net"] == pytest.approx(f["gross"] - f["waiver"]) and f["waiver_end"] > "2026-12-20", t
    assert OVR["funds"]["SIVR"]["fees"]["net"] == pytest.approx(0.003)
    assert OVR["funds"]["IAUM"]["fees"]["net"] == pytest.approx(0.0007)


def test_no_open_end_fund_and_no_leveraged_or_inverse_product_is_tagged():
    assert "PDBC" not in OVR["funds"]                  # a '40 Act fund in the mutual-fund file, with holdings
    for t in ("UGL", "GLL", "AGQ", "ZSL", "BITX", "BITI", "SBIT", "ETHU", "ETHD", "UCO", "SCO", "BOIL", "KOLD", "DBP", "BITO"):
        assert t not in OVR["funds"], t


def test_trusts_share_one_series_key_per_trust_only_where_one_trust_trades_under_two_tickers():
    keys = [e["series_key"] for e in OVR["funds"].values()]
    dupes = {k for k in keys if keys.count(k) > 1}
    assert dupes == set()                              # ARKB and TBIT are two tickers of one trust: they carry X:ARKB and X:TBIT
    assert OVR["funds"]["ARKB"]["cik"] == OVR["funds"]["TBIT"]["cik"]


# ---- Part B: exchange-listed closed-end funds ----

CEF_EXCH = {"fields": ["cik", "name", "ticker", "exchange"], "data": [
    [1510599, "PIMCO Dynamic Income Fund", "PDI", "NYSE"],
    [1263994, "REAVES UTILITY INCOME FUND", "UTG", "NYSE"],
    [794685, "GABELLI EQUITY TRUST INC", "GAB", "NYSE"],
    [794685, "GABELLI EQUITY TRUST INC", "GAB-PH", "NYSE"],             # the trust's preferred shares
    [320193, "Apple Inc.", "AAPL", "Nasdaq"],                           # an operating company: no N-PORT
    [884394, "SPDR S&P 500 ETF TRUST", "SPY", "NYSE"],                  # a trust the overrides already index
    [1067839, "Invesco QQQ Trust, Series 1", "QQQ", "Nasdaq"],
    [2230, "ADAMS DIVERSIFIED EQUITY FUND, INC.", "ADX", "NYSE"],
    [555, "ONE FUND", "DUPE", "NYSE"], [556, "ANOTHER FUND", "DUPE", "NYSE"],   # one symbol, two filers: ambiguous
    [777, "OTC TENDER FUND", "OTCF", "OTC"],
    [888, "NO TICKER", "", None],
    [1495222, "Oxford Lane Capital Corp.", "OXLC", "Nasdaq"], [1495222, "Oxford Lane Capital Corp.", "OXLCM", "Nasdaq"],
    [1495222, "Oxford Lane Capital Corp.", "OXLCO", "Nasdaq"],           # the fund's preferred shares and notes
    [1517767, "Carlyle Credit Income Fund", "CCIF", "NYSE"], [1517767, "Carlyle Credit Income Fund", "CCID", "NYSE"],   # a tie: file order
    [1756404, "Principal Real Asset Fund", "PDSRX", None], [1756404, "Principal Real Asset Fund", "PDSKX", None],     # two classes of an interval fund
    [909112, "TEMPLETON EMERGING MARKETS INCOME FUND", "TXEMF", "OTC"], [909112, "TEMPLETON EMERGING MARKETS INCOME FUND", "TEI", "NYSE"],
]}
CEF_FILERS = {"1510599", "1263994", "794685", "2230", "884394", "555", "556", "777", "888", "1495222", "1517767", "1756404", "909112"}      # CIKs whose latest N-PORT has no series id


def test_closed_end_funds_map_by_cik_to_the_filer_series_key():
    idx = build_index(MF, EXCH, OVR)
    rows = tickers.closed_end(CEF_EXCH, CEF_FILERS, idx)
    assert rows["PDI"] == {"series_key": "C:1510599", "class_id": "X:PDI", "cik": "1510599", "kind": "cef",
                           "name": "PIMCO Dynamic Income Fund", "asset": None, "src": "sec_cef"}
    assert {"UTG", "GAB", "ADX", "OTCF"} <= set(rows)
    assert all(r["kind"] in ("cef", "interval") and r["series_key"] == f"C:{r['cik']}" for r in rows.values())


def test_closed_end_takes_one_listed_symbol_a_filer_and_every_interval_class():
    rows = tickers.closed_end(CEF_EXCH, CEF_FILERS, build_index(MF, EXCH, OVR))
    assert {"OXLC", "CCIF", "TEI"} <= set(rows) and not ({"OXLCM", "OXLCO", "CCID", "TXEMF"} & set(rows))
    assert rows["PDSRX"]["kind"] == rows["PDSKX"]["kind"] == "interval"
    assert rows["PDSRX"]["series_key"] == rows["PDSKX"]["series_key"] == "C:1756404"
    assert rows["PDSRX"]["class_id"] == "X:PDSRX" and rows["PDSKX"]["class_id"] == "X:PDSKX"
    assert rows["OXLC"]["kind"] == "cef"


def test_closed_end_leaves_out_what_is_not_a_plain_closed_end_fund():
    idx = build_index(MF, EXCH, OVR)
    rows = tickers.closed_end(CEF_EXCH, CEF_FILERS, idx)
    assert "AAPL" not in rows                       # does not file N-PORT
    assert "GAB-PH" not in rows                     # a preferred share is not the fund's common
    assert "SPY" not in rows and "QQQ" not in rows  # already indexed (by override)
    assert "DUPE" not in rows                       # one symbol on two filers: not guessed
    assert "" not in rows and not any(r["cik"] == "888" for r in rows.values())


def test_closed_end_never_takes_a_symbol_or_filer_the_index_already_has():
    idx = build_index(MF, EXCH, OVR)
    idx["ADXX"] = {"series_key": "C:2230", "class_id": "X:ADXX", "cik": "2230", "kind": "trust", "name": None, "asset": "gold", "src": "override"}
    rows = tickers.closed_end(CEF_EXCH, CEF_FILERS, idx)
    assert "ADX" not in rows                        # that filer's series key is already someone's
    idx2 = build_index(MF, EXCH, OVR)
    idx2["PDI"] = {"series_key": "S000000001", "class_id": "C000000001", "cik": "1", "kind": "mf", "name": None, "asset": None, "src": "sec_mf"}
    assert "PDI" not in tickers.closed_end(CEF_EXCH, CEF_FILERS, idx2)


def test_closed_end_needs_an_n_port_filer():
    idx = build_index(MF, EXCH, OVR)
    assert tickers.closed_end(CEF_EXCH, set(), idx) == {}
    assert set(tickers.closed_end(CEF_EXCH, {"1510599"}, idx)) == {"PDI"}


def test_n_port_filers_are_read_from_the_funds_table(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    for key in ("C:1510599", "C:0002230", "S000002932", "C:abc"):
        c.execute("insert into funds(series_key, name) values (?, 'x')", (key,))
    assert tickers.nport_filers(c) == {"1510599", "2230"}


def test_refresh_adds_closed_end_funds_whose_holdings_are_stored(tmp_path, monkeypatch):
    c = store.connect(str(tmp_path / "t.db"))
    _stub_fetch(monkeypatch, exch=CEF_EXCH)
    tickers.refresh(c)
    assert c.execute("select count(*) from tickers where kind = 'cef'").fetchone()[0] == 0     # no holdings loaded yet
    c.execute("insert into funds(series_key, name) values ('C:1510599', 'PIMCO Dynamic Income Fund')")
    n = tickers.refresh(c)
    row = c.execute("select ticker, series_key, class_id, cik, kind, name, asset, src from tickers where ticker = 'PDI'").fetchone()
    assert row == ("PDI", "C:1510599", "X:PDI", "1510599", "cef", "PIMCO Dynamic Income Fund", None, "sec_cef")
    assert c.execute("select kind from tickers where ticker = 'SPY'").fetchone()[0] == "etf"
    assert n == c.execute("select count(*) from tickers").fetchone()[0]
