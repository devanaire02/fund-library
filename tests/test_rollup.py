import json
from unittest import mock

import pytest

from pipeline import identify, rollup, store
from pipeline.rollup import all_funds, asset_type, bond_type, build_fund

AAPL_LEI = "HWUPKR0MPOU8FGXBT394"
GOOGL_LEI = "5493006MHB84DD0ZWV18"
TOYOTA_LEI = "5493000OSAFPR0YS3W98"
CHILD_LEI = "CHILDLEI00000000000001"
ANY = mock.ANY


@pytest.fixture
def db():
    return store.connect(":memory:")


def add_fund(db, key, name=None, lei=None, report_date="2026-09-30", dur=None, ig=None, net_assets=1e9):
    db.execute("INSERT OR REPLACE INTO funds(series_key, name, lei, net_assets, report_date, filed, form, accession, url, dur, ig) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (key, name or key, lei, net_assets, report_date, "2026-11-24", "NPORT-P", "acc-" + key, "https://example/" + key, dur, ig))


def add_idmap(db, ident, figi=None, ticker=None, name=None):
    db.execute("INSERT OR REPLACE INTO idmap(id, figi, ticker, name) VALUES (?,?,?,?)", (ident, figi, ticker, name))


def add_ticker(db, ticker, series_key):
    db.execute("INSERT OR REPLACE INTO tickers(ticker, series_key, kind) VALUES (?,?,?)", (ticker, series_key, "mf"))


def add_position(db, series, name=None, lei=None, cusip=None, isin=None, ticker=None, pct=0.0, asset_cat="EC",
                 issuer_cat="CORP", country=None, deriv_cat=None, sector=None, size=None, style=None):
    if not db.execute("SELECT 1 FROM funds WHERE series_key=?", (series,)).fetchone():
        add_fund(db, series)
    n = db.execute("SELECT COALESCE(MAX(n), 0) + 1 FROM positions WHERE series_key=?", (series,)).fetchone()[0]
    db.execute("INSERT INTO positions(series_key, n, name, title, lei, cusip, isin, ticker, pct, asset_cat, issuer_cat, country, deriv_cat) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (series, n, name, None, lei, cusip, isin, ticker, pct, asset_cat, issuer_cat, country, deriv_cat))
    if sector or country or size or style:
        idrow = db.execute("SELECT figi, ticker, name FROM idmap WHERE id = COALESCE(?, ?)", (isin, cusip)).fetchone()
        idrow = dict(zip(("figi", "ticker", "name"), idrow)) if idrow else None
        key = identify.issuer_key({"lei": lei, "name": name, "isin": isin, "cusip": cusip, "series_key": series, "n": n}, idrow)
        db.execute("INSERT OR REPLACE INTO securities(key, name, ticker, sector, country, size, style) VALUES (?,?,?,?,?,?,?)",
                   (key, name, ticker, sector, country, size, style))
    return n


def link(db, parent, child):
    add_fund(db, parent, lei=(parent + "X" * 18)[:18] + "00")
    add_fund(db, child, lei=(child + "X" * 18)[:18] + "00")
    lei = db.execute("SELECT lei FROM funds WHERE series_key=?", (child,)).fetchone()[0]
    add_position(db, parent, issuer_cat="RF", asset_cat="EC", lei=lei, pct=0.5)


def test_asset_type_map():
    assert [asset_type(*a) for a in [("EC", "CORP", None), ("EC", "RF", None), ("STIV", "RF", None), ("DBT", "UST", None),
                                     ("DIR", "CORP", "FUT"), ("EP", "CORP", None), ("ABS-MBS", "USGSE", None)]] == \
           ["stock", "fund", "cash", "bond", "derivative", "other", "bond"]


def test_bond_type_map():
    assert [bond_type(*a) for a in [("UST", "DBT"), ("USGA", "DBT"), ("USGSE", "DBT"), ("MUN", "DBT"), ("NUSS", "DBT"),
                                    ("CORP", "ABS-MBS"), ("CORP", "DBT")]] == \
           ["treasury", "agency", "agency", "muni", "foreign_gov", "securitized", "corporate"]


def test_fund_of_funds_flattens_by_lei(db):
    add_fund(db, "PARENT")
    add_position(db, "PARENT", issuer_cat="RF", asset_cat="EC", lei=CHILD_LEI, pct=0.40)
    add_fund(db, "CHILD", lei=CHILD_LEI)
    add_position(db, "CHILD", name="Apple Inc", lei=AAPL_LEI, pct=0.10)
    doc = build_fund(db, "PARENT")
    row = next(p for p in doc["pos"] if p["k"] == AAPL_LEI)
    assert row["p"] == pytest.approx(0.04) and row["via"] == "CHILD"
    assert doc["fof"][0] == {"s": "CHILD", "w": 0.40, "asof": ANY}


def test_fof_cusip_fallback(db):  # Review Focus 5
    add_fund(db, "CHILD")
    add_position(db, "CHILD", name="Apple Inc", lei=AAPL_LEI, pct=1.0)
    add_position(db, "PARENT", issuer_cat="RF", asset_cat="EC", lei=None, cusip="922908652", pct=0.5)
    add_idmap(db, "922908652", ticker="VTSNX")
    add_ticker(db, "VTSNX", series_key="CHILD")
    assert any(p.get("via") == "CHILD" for p in build_fund(db, "PARENT")["pos"])


def test_unmatched_fund_counts_as_not_classified(db):  # Review Focus 5
    add_position(db, "PARENT", issuer_cat="RF", asset_cat="EC", lei=None, cusip=None, pct=0.3)
    doc = build_fund(db, "PARENT")
    assert any(p["a"] == "fund" for p in doc["pos"]) and doc["x"]["alloc"]["long"]["not_classified"] >= 0.3


def test_leveraged_long_short_net(db):  # Review Focus 4
    add_position(db, "LEV", name="A", country="US", pct=1.20)
    add_position(db, "LEV", name="B", country="US", pct=-0.40)
    a = build_fund(db, "LEV")["x"]["alloc"]
    assert a["long"]["us_stock"] == pytest.approx(1.20) and a["short"]["us_stock"] == pytest.approx(0.40)
    assert a["net"]["us_stock"] == pytest.approx(0.80) and a["net"]["cash"] == pytest.approx(0.20)


def test_share_classes_merge(db):
    add_position(db, "F", name="Alphabet Inc Class A", lei=GOOGL_LEI, pct=0.02)
    add_position(db, "F", name="Alphabet Inc Class C", lei=GOOGL_LEI, pct=0.018)
    rows = [p for p in build_fund(db, "F")["pos"] if p["k"] == GOOGL_LEI]
    assert len(rows) == 1 and rows[0]["p"] == pytest.approx(0.038)


def test_fold_after_exposures(db):
    add_position(db, "F", name="Big", sector="technology", pct=0.5)
    add_position(db, "F", name="Tiny1", sector="energy", pct=0.00005)
    add_position(db, "F", name="Tiny2", sector="energy", pct=0.00004)
    doc = build_fund(db, "F")
    assert len(doc["pos"]) == 1 and doc["other"] == pytest.approx(0.00009) and doc["x"]["sector"]["energy"] > 0


def test_cycle_is_safe(db):
    link(db, "A", "B")
    link(db, "B", "A")
    build_fund(db, "A")  # returns without recursion error


def test_depth_limit_is_three(db):
    for i in range(6):
        link(db, f"L{i}", f"L{i + 1}")
    add_position(db, "L6", name="Deep", lei=AAPL_LEI, pct=1.0)
    doc = build_fund(db, "L0")
    # L0 -> L1 -> L2 -> L3 is three levels below L0; L3's fund holding is not looked through.
    assert not any(p["k"] == AAPL_LEI for p in doc["pos"])
    assert any(p["a"] == "fund" for p in doc["pos"])


def test_via_is_top_level_child(db):
    link(db, "TOP", "MID")
    link(db, "MID", "LOW")
    add_position(db, "LOW", name="Apple Inc", lei=AAPL_LEI, pct=1.0)
    doc = build_fund(db, "TOP")
    row = next(p for p in doc["pos"] if p["k"] == AAPL_LEI)
    assert row["via"] == "MID" and row["p"] == pytest.approx(0.25)
    assert [f["s"] for f in doc["fof"]] == ["MID"]


def test_no_cusip_or_isin_in_document(db):
    add_position(db, "F", cusip="123456789", isin="US1234567890", pct=0.4)
    add_position(db, "F", name="Named", cusip="987654321", isin="US9876543210", pct=0.3)
    text = json.dumps(build_fund(db, "F"))
    for s in ("123456789", "US1234567890", "987654321", "US9876543210"):
        assert s not in text
    assert "U:F:1" in text


def test_cross_fund_lei_reconciliation(db):
    add_idmap(db, "JP3633400001", figi="BBG000BJ1111", name="Toyota Motor Corp")
    add_position(db, "A", name="Toyota Motor Corp", lei=TOYOTA_LEI, isin="JP3633400001", pct=0.1)
    add_position(db, "B", name="TOYOTA MOTOR CORP", lei=None, isin="JP3633400001", pct=0.2)
    assert [p["k"] for p in build_fund(db, "A")["pos"]] == [TOYOTA_LEI]
    assert [p["k"] for p in build_fund(db, "B")["pos"]] == [TOYOTA_LEI]


def test_bondmix_by_type(db):
    add_position(db, "B", name="T", asset_cat="DBT", issuer_cat="UST", pct=0.3)
    add_position(db, "B", name="G", asset_cat="DBT", issuer_cat="USGA", pct=0.1)
    add_position(db, "B", name="M", asset_cat="DBT", issuer_cat="MUN", pct=0.1)
    add_position(db, "B", name="C", asset_cat="DBT", issuer_cat="CORP", pct=0.3)
    add_position(db, "B", name="S", asset_cat="ABS-MBS", issuer_cat="USGSE", pct=0.2)
    mix = build_fund(db, "B")["x"]["bondmix"]
    assert mix["treasury"] == pytest.approx(0.3) and mix["agency"] == pytest.approx(0.1) and mix["muni"] == pytest.approx(0.1)
    assert mix["corporate"] == pytest.approx(0.3) and mix["securitized"] == pytest.approx(0.2)
    assert mix["not_classified"] == 0 and mix["foreign_gov"] == 0


def test_stock_exposures_are_shares_of_long_stock(db):
    add_position(db, "S", name="A", country="US", sector="technology", size="L", style="G", pct=0.3)
    add_position(db, "S", name="B", country="JP", sector="industrials", size="M", style="V", pct=0.1)
    add_position(db, "S", name="C", country="US", pct=0.1)
    x = build_fund(db, "S")["x"]
    assert x["sector"]["technology"] == pytest.approx(0.6) and x["sector"]["industrials"] == pytest.approx(0.2)
    assert x["sector"]["not_classified"] == pytest.approx(0.2)
    assert x["region"]["japan"] == pytest.approx(0.2) and x["region"]["north_america"] == pytest.approx(0.8)
    assert x["ss"]["LG"] == pytest.approx(0.6) and x["ss"]["MV"] == pytest.approx(0.2) and x["ss"]["not_classified"] == pytest.approx(0.2)
    assert sum(x["sector"].values()) == pytest.approx(1.0)


def test_no_stock_gives_zero_exposures(db):
    add_position(db, "B", name="T", asset_cat="DBT", issuer_cat="UST", pct=0.5)
    x = build_fund(db, "B")["x"]
    assert all(v == 0 for v in x["sector"].values()) and "not_classified" in x["sector"]
    assert all(v == 0 for v in x["ss"].values()) and "not_classified" in x["region"]


def test_cov_and_partial(db):
    add_position(db, "C", name="A", country="US", pct=0.6)
    add_position(db, "C", name="B", pct=0.2)  # stock, country unknown
    doc = build_fund(db, "C")
    assert doc["cov"] == pytest.approx(0.8) and doc["partial"] is False
    add_position(db, "D1", name="Fut", asset_cat="DIR", deriv_cat="FUT", pct=0.06)
    add_position(db, "D2", name="Fut", asset_cat="DIR", deriv_cat="FUT", pct=0.04)
    add_position(db, "D2", name="Stk", country="US", pct=0.8)
    assert build_fund(db, "D1")["partial"] is True and build_fund(db, "D2")["partial"] is False
    add_position(db, "D3", name="Fut", asset_cat="DIR", deriv_cat="FUT", pct=0.01)  # 99% cash remainder with derivatives
    assert build_fund(db, "D3")["partial"] is True


def test_fof_bond_stats_are_child_weighted(db):
    add_fund(db, "P")
    for lei, w, dur, ig in (("AAAA0000000000000001", 0.5, 6.0, 0.9), ("AAAA0000000000000002", 0.3, 4.0, 0.7), ("AAAA0000000000000003", 0.1, None, None)):
        add_fund(db, lei[-1], lei=lei, dur=dur, ig=ig)
        add_position(db, lei[-1], name="x" + lei[-1], asset_cat="DBT", issuer_cat="UST", pct=1.0)
        add_position(db, "P", issuer_cat="RF", asset_cat="EC", lei=lei, pct=w)
    bond = build_fund(db, "P")["x"]["bond"]
    assert bond["dur"] == pytest.approx((6 * 0.5 + 4 * 0.3) / 0.8) and bond["ig"] == pytest.approx((0.9 * 0.5 + 0.7 * 0.3) / 0.8)


def test_document_header_and_ordering(db):
    add_fund(db, "H", name="Hello Fund", report_date="2026-09-30", net_assets=5e8)
    add_position(db, "H", name="Small", country="US", pct=0.01)
    add_position(db, "H", name="Large", country="US", pct=0.20)
    add_position(db, "H", name="Mid", country="US", pct=0.01)
    doc = build_fund(db, "H")
    assert (doc["s"], doc["n"], doc["asof"], doc["filed"], doc["src"], doc["na"]) == ("H", "Hello Fund", "2026-09-30", "2026-11-24", "sec_nport", 5e8)
    assert doc["stale"] is False and doc["alt"] is None and doc["fof"] == [] and doc["url"] == "https://example/H"
    assert [p["p"] for p in doc["pos"]] == [0.2, 0.01, 0.01]
    assert [p["k"] for p in doc["pos"]][1:] == sorted(p["k"] for p in doc["pos"])[1:]
    assert all(None not in p.values() for p in doc["pos"])


def test_all_funds_skips_a_broken_fund(db):
    add_position(db, "GOOD", name="A", country="US", pct=0.5)
    add_position(db, "BAD", name="B", country="US", pct="oops")
    add_position(db, "ZOK", name="C", country="US", pct=0.5)
    assert [s for s, _ in all_funds(db)] == ["GOOD", "ZOK"]


# ---- fix round 1 ----

def test_figi_shared_by_two_leis_stays_unmapped(db):
    for ident in ("JP0000000001", "JP0000000002", "JP0000000003"):
        add_idmap(db, ident, figi="BBG000SHARED", name="Shared Co")
    add_position(db, "A", name="Shared Co", lei=TOYOTA_LEI, isin="JP0000000001", pct=0.1)
    add_position(db, "B", name="Shared Co", lei=AAPL_LEI, isin="JP0000000002", pct=0.1)
    add_position(db, "C", name="Shared Co", lei=None, isin="JP0000000003", pct=0.1)
    assert [p["k"] for p in build_fund(db, "C")["pos"]] == ["N:SHARED"]  # normal chain, not either LEI
    assert [p["k"] for p in build_fund(db, "A")["pos"]] == [TOYOTA_LEI]


def _all_text(doc):
    return json.dumps(doc)


def test_name_embedding_cusip_is_scrubbed(db):
    add_position(db, "F", name="Foo 123456789 Corp", cusip="123456789", pct=0.4)
    doc = build_fund(db, "F")
    assert "123456789" not in _all_text(doc)
    assert doc["pos"][0]["n"] == "Foo Corp" and doc["pos"][0]["k"] == "U:F:1"


def test_ticker_equal_to_cusip_is_dropped(db):
    add_position(db, "F", name="Foo", lei=AAPL_LEI, cusip="123456789", ticker="123456789", pct=0.4)
    row = build_fund(db, "F")["pos"][0]
    assert "t" not in row and row["k"] == AAPL_LEI


def test_isin_only_position_with_cusip_part_in_name(db):
    add_position(db, "F", name="Apple 037833100 Inc", isin="US0378331005", pct=0.4)
    doc = build_fund(db, "F")
    text = _all_text(doc)
    assert "037833100" not in text and "US0378331005" not in text
    assert doc["pos"][0]["n"] == "Apple Inc"


def test_name_that_is_only_an_identifier_is_omitted(db):
    add_position(db, "F", name="123456789", cusip="123456789", pct=0.4)
    assert "n" not in build_fund(db, "F")["pos"][0]


def test_final_check_raises_and_all_funds_skips(db, monkeypatch):
    # the scrub takes identifiers out first, so the final check can only fire if the scrub misses one: switch it off
    monkeypatch.setattr(rollup, "_scrub", lambda ctx, text: text)
    add_fund(db, "BADNAME", name="Fund 037833100")
    add_position(db, "BADNAME", name="Foo", cusip="037833100", pct=0.5)
    add_position(db, "GOOD", name="Foo", pct=0.5)
    with pytest.raises(ValueError):
        build_fund(db, "BADNAME")
    assert [s for s, _ in all_funds(db)] == ["GOOD"]


def test_classified_u_key_keeps_its_sector(db):
    add_position(db, "F", name="Foo", cusip="123456789", sector="energy", country="US", pct=0.5)
    # security row is stored under the pre-rewrite key (N:FOO here); the row keeps its sector
    doc = build_fund(db, "F")
    assert doc["pos"][0]["sec"] == "energy"
    db.execute("DELETE FROM positions"); db.execute("DELETE FROM securities")
    add_position(db, "G", name=None, cusip="987654321", sector="energy", country="US", pct=0.5)
    row = build_fund(db, "G")["pos"][0]
    assert row["k"] == "U:G:1" and row["sec"] == "energy"


def test_unknown_sector_is_omitted_and_not_classified(db):
    add_position(db, "F", name="Foo", sector="astrology", country="US", pct=0.5)
    doc = build_fund(db, "F")
    assert "sec" not in doc["pos"][0] and doc["x"]["sector"]["not_classified"] == pytest.approx(1.0)


def test_depth_leaf_at_level_3_reached_level_4_not(db):
    for i in range(4):
        link(db, f"L{i}", f"L{i + 1}")
    add_position(db, "L3", name="Reached", lei=AAPL_LEI, pct=0.8)
    add_position(db, "L4", name="TooDeep", lei=GOOGL_LEI, pct=1.0)
    doc = build_fund(db, "L0")
    keys = {p["k"] for p in doc["pos"]}
    assert AAPL_LEI in keys and GOOGL_LEI not in keys
    assert next(p for p in doc["pos"] if p["k"] == AAPL_LEI)["p"] == pytest.approx(0.5 ** 3 * 0.8)  # 0.1


def test_negative_remainder_goes_to_short_cash(db):
    add_position(db, "F", name="A", country="US", pct=1.2)
    a = build_fund(db, "F")["x"]["alloc"]
    assert a["short"]["cash"] == pytest.approx(0.2) and a["long"]["cash"] == 0 and a["net"]["cash"] == pytest.approx(-0.2)


def test_bond_without_issuer_category_is_not_classified_in_bondmix(db):
    add_position(db, "B", name="Mystery", asset_cat="DBT", issuer_cat=None, pct=0.5)
    mix = build_fund(db, "B")["x"]["bondmix"]
    assert mix["not_classified"] == pytest.approx(1.0) and mix["corporate"] == 0


def test_cycle_weights_and_leftover_fund_row(db):
    link(db, "A", "B")
    link(db, "B", "A")
    doc = build_fund(db, "A")
    funds = [p for p in doc["pos"] if p["a"] == "fund"]
    assert len(funds) == 1 and funds[0]["p"] == pytest.approx(0.25) and funds[0]["via"] == "B"
    assert [f["s"] for f in doc["fof"]] == ["B"]
    assert doc["x"]["alloc"]["long"]["not_classified"] == pytest.approx(0.25)
    assert doc["x"]["alloc"]["long"]["cash"] == pytest.approx(0.75)


# ---- Task 10 carry-overs from Task 9 ----

def test_strip_removes_isin_before_the_cusip_inside_it():
    assert rollup._strip("Apple US0378331005 Inc", {"037833100", "US0378331005"}) == "Apple Inc"
    assert rollup._strip("Apple US0378331005 Inc", {"US0378331005", "037833100"}) == "Apple Inc"


def test_cusip_digits_in_url_do_not_skip_the_fund(db):
    add_fund(db, "F", name="Fine Fund")
    db.execute("UPDATE funds SET url = 'https://example/123456789/primary_doc.xml', net_assets = 123456789 WHERE series_key = 'F'")
    add_position(db, "F", name="Foo", cusip="123456789", pct=0.5)
    doc = build_fund(db, "F")
    assert doc["url"].endswith("123456789/primary_doc.xml") and doc["na"] == 123456789
    assert [s for s, _ in all_funds(db)] == ["F"]


# ---- bond.dur is the bond part's duration (final review) ----

def _dv01_fund(db, key, dur_whole_fund, stock=0.6, bond=0.4):
    """A direct holder whose filed duration (dv01 over the whole fund) is `dur_whole_fund`, with `bond` of its assets in bonds."""
    add_fund(db, key, dur=dur_whole_fund)
    if stock:
        add_position(db, key, name="Stk", lei=AAPL_LEI, country="US", pct=stock)
    if bond:
        add_position(db, key, name="Bnd", asset_cat="DBT", issuer_cat="UST", pct=bond)


def test_a_sixty_forty_funds_duration_is_its_bond_part(db):
    _dv01_fund(db, "M", dur_whole_fund=1.6)                   # 4-year bonds are 40% of the fund: dv01 over the whole fund gives 1.6
    assert build_fund(db, "M")["x"]["bond"]["dur"] == pytest.approx(4.0)


def test_an_all_bond_funds_duration_is_unchanged(db):
    _dv01_fund(db, "B", dur_whole_fund=6.5, stock=0, bond=1.0)
    assert build_fund(db, "B")["x"]["bond"]["dur"] == pytest.approx(6.5)


def test_a_fund_with_one_percent_bonds_has_no_duration(db):
    _dv01_fund(db, "T", dur_whole_fund=0.05, stock=0.99, bond=0.01)
    assert build_fund(db, "T")["x"]["bond"]["dur"] is None


def test_a_fund_with_no_bonds_and_no_duration_stays_none(db):
    _dv01_fund(db, "S", dur_whole_fund=None, stock=1.0, bond=0)
    assert build_fund(db, "S")["x"]["bond"]["dur"] is None


def test_a_fund_of_funds_averages_its_childrens_bond_part_durations(db):
    add_fund(db, "P")
    # child A is all bonds (dur 6.0); child B is 60/40 with a filed 1.6, so its bonds run 4.0; child C has 1% bonds: skipped
    for lei, dur, stock, bond in (("AAAA0000000000000001", 6.0, 0, 1.0), ("AAAA0000000000000002", 1.6, 0.6, 0.4),
                                  ("AAAA0000000000000003", 0.05, 0.99, 0.01)):
        add_fund(db, lei[-1], lei=lei, dur=dur)
        if stock:
            add_position(db, lei[-1], name="s" + lei[-1], lei=AAPL_LEI, country="US", pct=stock)
        add_position(db, lei[-1], name="b" + lei[-1], asset_cat="DBT", issuer_cat="UST", pct=bond)
        add_position(db, "P", issuer_cat="RF", asset_cat="EC", lei=lei, pct=0.3)
    assert build_fund(db, "P")["x"]["bond"]["dur"] == pytest.approx((6.0 + 4.0) / 2)


def test_a_bond_part_duration_above_35_years_is_not_published(db):
    _dv01_fund(db, "L", dur_whole_fund=3.6, stock=0.9, bond=0.08)       # 3.6 / 0.08 = 45 years: a derivative overlay, not bonds
    assert build_fund(db, "L")["x"]["bond"]["dur"] is None
    _dv01_fund(db, "OK", dur_whole_fund=2.8, stock=0.9, bond=0.08)      # 35 years exactly is kept
    assert build_fund(db, "OK")["x"]["bond"]["dur"] == pytest.approx(35.0)
    add_fund(db, "P")
    for lei, dur in (("AAAA0000000000000001", 3.6), ("AAAA0000000000000002", 2.0)):   # a child's inflated figure is skipped too
        add_fund(db, lei[-1], lei=lei, dur=dur)
        add_position(db, lei[-1], name="s" + lei[-1], lei=AAPL_LEI, country="US", pct=0.9 if dur > 3 else 0.5)
        add_position(db, lei[-1], name="b" + lei[-1], asset_cat="DBT", issuer_cat="UST", pct=0.08 if dur > 3 else 0.5)
        add_position(db, "P", issuer_cat="RF", asset_cat="EC", lei=lei, pct=0.3)
    assert build_fund(db, "P")["x"]["bond"]["dur"] == pytest.approx(4.0)


# ---- funds of funds from the bulk set: fund holdings coded as stock --------------------------

def test_bulk_coded_fund_of_funds_is_looked_through_by_ticker(db):
    # the bulk set codes the target-date fund's holdings of other funds as plain equity
    add_fund(db, "PARENT", name="Target 2045")
    add_position(db, "PARENT", name="Total Stock Market Index Fund", ticker="KIDSX", asset_cat="EC", issuer_cat="CORP", pct=0.5)
    add_position(db, "PARENT", name="Money Market Fund", asset_cat="STIV", issuer_cat="RF", pct=0.02)
    add_ticker(db, "KIDSX", "CHILD")
    add_position(db, "CHILD", name="Apple Inc", lei=AAPL_LEI, country="US", pct=0.06)
    add_position(db, "CHILD", name="Alphabet Inc", lei=GOOGL_LEI, country="US", pct=0.04)
    doc = build_fund(db, "PARENT")
    assert doc["fof"] == [{"s": "CHILD", "w": 0.5, "asof": ANY}]
    apple = next(p for p in doc["pos"] if p["k"] == AAPL_LEI)
    assert apple["p"] == pytest.approx(0.03) and apple["via"] == "CHILD" and apple["a"] == "stock"
    assert not any(p.get("t") == "KIDSX" for p in doc["pos"])          # the fund row itself is gone


def test_bulk_coded_fund_holding_found_by_mapped_ticker_or_lei(db):
    add_idmap(db, "US9229087690", figi="BBG000000001", ticker="KIDTX", name="TOTAL STOCK MKT IDX")
    add_ticker(db, "KIDTX", "CHILD1")
    add_fund(db, "CHILD2", lei="CHILD2LEI00000000099")
    add_position(db, "PARENT", name="Total Stock", isin="US9229087690", asset_cat="EC", issuer_cat=None, pct=0.4)
    add_position(db, "PARENT", name="Intl Stock", lei="CHILD2LEI00000000099", asset_cat="EP", issuer_cat="OTHER", pct=0.3)
    add_position(db, "CHILD1", name="Apple Inc", lei=AAPL_LEI, pct=0.1)
    add_position(db, "CHILD2", name="Toyota", lei=TOYOTA_LEI, pct=0.2)
    doc = build_fund(db, "PARENT")
    assert [f["s"] for f in doc["fof"]] == ["CHILD1", "CHILD2"]
    assert next(p for p in doc["pos"] if p["k"] == AAPL_LEI)["via"] == "CHILD1"
    assert next(p for p in doc["pos"] if p["k"] == TOYOTA_LEI)["p"] == pytest.approx(0.06)


def test_plain_stock_whose_ticker_is_not_a_fund_is_unaffected(db):
    add_ticker(db, "KIDSX", "CHILD")
    add_position(db, "CHILD", name="Apple Inc", lei=AAPL_LEI, pct=0.06)
    add_position(db, "F", name="Microsoft", lei=GOOGL_LEI, ticker="MSFT", country="US", pct=0.3)
    doc = build_fund(db, "F")
    assert doc["fof"] == [] and [(p["k"], p["a"], p.get("t")) for p in doc["pos"]] == [(GOOGL_LEI, "stock", "MSFT")]


def test_a_foreign_stock_sharing_a_fund_ticker_is_not_looked_through(db):
    # a gold fund's UK miner whose ticker is also a US Treasury fund's class ticker
    add_ticker(db, "EDV", "TREAS")
    add_position(db, "TREAS", name="US Treasury Strip", asset_cat="DBT", issuer_cat="UST", pct=0.9)
    add_position(db, "GOLD", name="Mining plc", ticker="EDV", asset_cat="EC", issuer_cat="CORP", country="GB", pct=0.3)
    doc = build_fund(db, "GOLD")
    assert doc["fof"] == []
    assert [(p["a"], p.get("t"), p.get("via")) for p in doc["pos"]] == [("stock", "EDV", None)]


def test_a_foreign_stock_whose_mapped_ticker_is_a_fund_is_not_looked_through(db):
    add_idmap(db, "GB0000000001", figi="BBG000000009", ticker="EDV", name="MINING PLC")
    add_ticker(db, "EDV", "TREAS")
    add_position(db, "TREAS", name="US Treasury Strip", asset_cat="DBT", issuer_cat="UST", pct=0.9)
    add_position(db, "GOLD", name="Mining plc", isin="GB0000000001", asset_cat="EC", issuer_cat="CORP", country="GB", pct=0.3)
    doc = build_fund(db, "GOLD")
    assert doc["fof"] == [] and [p["a"] for p in doc["pos"]] == ["stock"]


def test_a_foreign_stock_coded_holding_found_by_lei_is_still_looked_through(db):
    add_fund(db, "CHILD", lei="CHILDLEI0000000000077")
    add_position(db, "CHILD", name="Apple Inc", lei=AAPL_LEI, pct=0.5)
    add_position(db, "PARENT", name="Global Fund", lei="CHILDLEI0000000000077", asset_cat="EC", issuer_cat="CORP",
                 country="IE", pct=0.4)
    doc = build_fund(db, "PARENT")
    assert [f["s"] for f in doc["fof"]] == ["CHILD"]


def test_a_coded_fund_holding_abroad_still_matches_by_ticker(db):
    add_ticker(db, "KIDIX", "CHILD")
    add_position(db, "CHILD", name="Apple Inc", lei=AAPL_LEI, pct=0.5)
    add_position(db, "PARENT", name="Intl Index Fund", ticker="KIDIX", asset_cat="EC", issuer_cat="RF", country="IE", pct=0.4)
    doc = build_fund(db, "PARENT")
    assert [f["s"] for f in doc["fof"]] == ["CHILD"]


def test_a_stock_row_naming_the_fund_itself_is_not_looked_through(db):
    add_ticker(db, "SELFX", "F")
    add_position(db, "F", name="Own shares", ticker="SELFX", lei=AAPL_LEI, pct=0.3)
    doc = build_fund(db, "F")
    assert doc["fof"] == [] and doc["pos"][0]["a"] == "stock"


# ---- identifier-shaped values are scrubbed, not the whole fund ------------------------------

APPLE_CUSIP, APPLE_ISIN, MSFT_CUSIP = "037833100", "US0378331005", "594918104"


def test_identifier_shaped_values_are_scrubbed_and_the_guard_passes(db, tmp_path):
    from pipeline import publish
    # another fund holds the real identifiers, so the publish guard knows them
    add_position(db, "OTHER", name="Apple Inc", cusip=APPLE_CUSIP, isin=APPLE_ISIN, pct=0.5)
    add_position(db, "OTHER", name="Microsoft Corp", cusip=MSFT_CUSIP, pct=0.4)
    add_idmap(db, "JP3633400009", ticker=MSFT_CUSIP)            # a mapping whose ticker field holds a CUSIP
    add_fund(db, "F", name="Fund F")
    add_position(db, "F", name="Widget Corp", lei=AAPL_LEI, ticker=APPLE_CUSIP, country="US", pct=0.3)
    add_position(db, "F", name=f"Gadget {APPLE_ISIN} Holdings", lei=GOOGL_LEI, ticker="GDGT", country="US", pct=0.2)
    add_position(db, "F", name="Gizmo Co", isin="JP3633400009", country="JP", pct=0.1)
    doc = build_fund(db, "F")
    assert doc["pos"] == [
        {"k": AAPL_LEI, "n": "Widget Corp", "a": "stock", "p": 0.3, "c": "US"},                  # t dropped
        {"k": GOOGL_LEI, "n": "Gadget Holdings", "t": "GDGT", "a": "stock", "p": 0.2, "c": "US"},  # ISIN taken out of n
        {"k": "U:F:3", "n": "Gizmo Co", "a": "stock", "p": 0.1, "c": "JP"},                       # T:{cusip} rewritten, t dropped
    ]
    m = publish.write_site(db, tmp_path, sources={})
    assert m["counts"]["dropped"] == 0
    assert json.loads((tmp_path / "h" / "F.json").read_text())["pos"] == doc["pos"]


def test_identifier_in_the_fund_name_is_scrubbed(db):
    add_position(db, "OTHER", name="Apple Inc", cusip=APPLE_CUSIP, pct=0.5)
    add_fund(db, "F", name=f"Fund {APPLE_CUSIP} Shares")
    add_position(db, "F", name="Foo", lei=AAPL_LEI, pct=0.5)
    assert build_fund(db, "F")["n"] == "Fund Shares"


def test_a_junk_value_in_an_identifier_column_does_not_skip_the_fund(db):
    # "CASH" in the CUSIP column is not an identifier: another row's name that contains it is fine
    add_position(db, "F", name="Cash", cusip="CASH", asset_cat="STIV", issuer_cat="RF", pct=0.1)
    add_position(db, "F", name="Cash Collateral Account", lei=AAPL_LEI, pct=0.2)
    doc = build_fund(db, "F")
    assert any(p.get("n") == "Cash Collateral Account" for p in doc["pos"])
    assert [s for s, _ in all_funds(db)] == ["F"]


def test_a_figi_shaped_like_an_isin_is_not_scrubbed(db):
    from pipeline import idcheck
    figi = next(f"BBG000B9XRY{d}" for d in "0123456789" if idcheck.isin_ok(f"BBG000B9XRY{d}"))
    add_idmap(db, "US0000000001", figi=figi)
    add_position(db, "F", name=None, isin="US0000000001", pct=0.5)
    assert build_fund(db, "F")["pos"][0]["k"] == f"F:{figi}"


# ---- caches do not change what is built -----------------------------------------------------

def _family(db):
    """Funds of funds sharing underlying funds, a cycle, a chain deeper than MAX_DEPTH and a bulk-coded holding."""
    for child, names in (("IDX1", ["Apple Inc", "Alphabet Inc"]), ("IDX2", ["Toyota", "Treasury Note"])):
        add_fund(db, child, lei=(child + "L" * 18)[:18] + "00", dur=6.0)
        for i, nm in enumerate(names):
            asset = ("DBT", "UST") if nm.startswith("Treasury") else ("EC", "CORP")
            add_position(db, child, name=nm, lei=[AAPL_LEI, GOOGL_LEI, TOYOTA_LEI, None][(child == "IDX2") * 2 + i],
                         cusip=None, asset_cat=asset[0], issuer_cat=asset[1], country="US", pct=0.3 + 0.1 * i)
    add_ticker(db, "IDXTX", "IDX2")
    for k, w in (("TD2030", 0.6), ("TD2040", 0.7), ("TD2050", 0.8)):
        add_position(db, k, name="Index One", lei="IDX1" + "L" * 14 + "00", asset_cat="EC", issuer_cat="RF", pct=w)
        add_position(db, k, name="Index Two", ticker="IDXTX", asset_cat="EC", issuer_cat="CORP", pct=1 - w - 0.02)
        add_position(db, k, name="Cash", asset_cat="STIV", issuer_cat="RF", pct=0.02)
    link(db, "CYA", "CYB")
    link(db, "CYB", "CYA")
    for i in range(4):
        link(db, f"D{i}", f"D{i + 1}")
    add_position(db, "D4", name="Deep", lei=AAPL_LEI, pct=1.0)
    add_position(db, "D2", name="Index One", lei="IDX1" + "L" * 14 + "00", asset_cat="EC", issuer_cat="RF", pct=0.1)


def test_caches_do_not_change_any_document(db, monkeypatch):
    _family(db)
    shared = dict(all_funds(db))                                # one context: positions and leaf rows are reused
    monkeypatch.setattr(rollup._Ctx, "leaf", lambda self, series: None)
    monkeypatch.setattr(rollup, "POSITIONS_CACHE_ROWS", 0)
    alone = {k: build_fund(db, k) for k in shared}              # a fresh context per fund, no leaf rows
    assert set(shared) >= {"TD2030", "TD2040", "TD2050", "CYA", "D0"}
    assert json.dumps(shared, sort_keys=True) == json.dumps(alone, sort_keys=True)
    assert shared["TD2040"]["fof"] and any(p.get("via") == "IDX2" for p in shared["TD2050"]["pos"])


# ---- one company, one key: a FIGI's issuer by majority of registrants (live fix 4) ----------

CVX_LEI = "UXIATLMHWOTM2FM48A45"        # the issuer most registrants name
STRAY_LEI = "549300STRAYLEI000099"      # a stray LEI for the same security
CVX_FIGI = "BBG000K4ND22"


def filer(db, series, cik):
    """A fund series whose latest filing came from registrant `cik` (None: no CIK on record)."""
    add_fund(db, series)
    if cik is not None:
        db.execute("INSERT OR REPLACE INTO filings(accession, series_key, cik, report_date, filed, form) VALUES (?,?,?,?,?,?)",
                   ("acc-" + series, series, cik, "2026-09-30", "2026-11-24", "NPORT-P"))


_isin = [0]


def hold_cvx(db, series, lei, rows=1):
    """`series` holds Chevron (one FIGI, a different ISIN per holding) under `lei`, in `rows` lot rows."""
    for _ in range(rows):
        _isin[0] += 1
        isin = f"US16676{_isin[0]:04d}5"
        add_idmap(db, isin, figi=CVX_FIGI, ticker="CVX", name="CHEVRON CORP")
        add_position(db, series, name="Chevron Corp", lei=lei, isin=isin, country="US", pct=0.01)


def registrants(db, lei, how_many, first_cik, series_each=1, tag=None):
    """`how_many` registrants (CIKs from `first_cik`), each filing `series_each` series that name `lei`. Returns the series."""
    out = []
    for r in range(how_many):
        for s in range(series_each):
            series = f"{tag or lei[:4]}_{first_cik + r}_{s}"
            filer(db, series, str(first_cik + r))
            hold_cvx(db, series, lei)
            out.append(series)
    return out


def key_of(db, series):
    return build_fund(db, series)["pos"][0]["k"]


def test_majority_needs_two_thirds_of_the_claims():
    assert identify.MAJORITY == 2 / 3 and identify.MIN_OVERRIDE == 3
    assert identify.majority({"A": 5, "B": 1}) == "A"
    assert identify.majority({"A": 2, "B": 1}) == "A" and identify.majority({"A": 4, "B": 2}) == "A"   # two thirds exactly
    assert identify.majority({"A": 3, "B": 2}) is None
    assert identify.majority({"A": 1, "B": 1}) is None
    assert identify.majority({"A": 1}) == "A"
    assert identify.majority({}) is None and identify.majority({"A": 0}) is None


def test_one_family_repeating_a_wrong_lei_does_not_outvote_twelve_registrants(db):
    family = registrants(db, STRAY_LEI, 1, 1, series_each=40)              # one registrant, 40 series, one vendor's error
    for s in family[::2]:                                                   # its CIK as the bulk file and a filing write it
        db.execute("UPDATE filings SET cik = '0000000001' WHERE series_key = ?", (s,))
    right = registrants(db, CVX_LEI, 12, 100)
    filer(db, "NOLEI", "999")
    hold_cvx(db, "NOLEI", None)
    assert rollup._Ctx(db).figi_lei == {CVX_FIGI: (CVX_LEI, 12)}
    assert key_of(db, right[0]) == CVX_LEI                                  # the right key stays
    assert key_of(db, family[0]) == key_of(db, family[1]) == CVX_LEI        # 12 registrants overrule the family's LEI
    assert key_of(db, "NOLEI") == CVX_LEI


def test_five_registrants_to_one_still_remaps(db):
    right = registrants(db, CVX_LEI, 5, 100, series_each=2)
    stray = registrants(db, STRAY_LEI, 1, 200)
    filer(db, "NOLEI", "999")
    hold_cvx(db, "NOLEI", None)
    assert rollup._Ctx(db).figi_lei == {CVX_FIGI: (CVX_LEI, 5)}
    assert {key_of(db, s) for s in right + stray + ["NOLEI"]} == {CVX_LEI}


def test_registrants_split_three_to_two_stay_unmapped(db):
    right = registrants(db, CVX_LEI, 3, 100, series_each=5)
    stray = registrants(db, STRAY_LEI, 2, 200)
    filer(db, "NOLEI", "999")
    hold_cvx(db, "NOLEI", None)
    assert rollup._Ctx(db).figi_lei == {}
    assert (key_of(db, right[0]), key_of(db, stray[0]), key_of(db, "NOLEI")) == (CVX_LEI, STRAY_LEI, "N:CHEVRON")


def test_a_filed_lei_is_overridden_only_when_three_registrants_name_the_majority(db):
    right = registrants(db, CVX_LEI, 2, 100)                               # 2 of 3 registrants: a majority, but only two
    stray = registrants(db, STRAY_LEI, 1, 200)
    filer(db, "NOLEI", "999")
    hold_cvx(db, "NOLEI", None)
    assert rollup._Ctx(db).figi_lei == {CVX_FIGI: (CVX_LEI, 2)}
    assert key_of(db, stray[0]) == STRAY_LEI                                # its own valid LEI stands
    assert key_of(db, "NOLEI") == CVX_LEI                                   # a position with no LEI takes the majority
    assert key_of(db, right[0]) == CVX_LEI


def test_series_without_a_cik_count_alone_and_lot_rows_count_once(db):
    for s in ("A1", "A2", "A3"):
        filer(db, s, None)                                                 # no CIK on record: each series is its own
        hold_cvx(db, s, CVX_LEI)
    filer(db, "LOTS", "300")
    hold_cvx(db, "LOTS", STRAY_LEI, rows=6)                                 # six lot rows of one holding in one fund
    assert rollup._Ctx(db).figi_lei == {CVX_FIGI: (CVX_LEI, 3)}
    assert {p["k"] for p in build_fund(db, "LOTS")["pos"]} == {CVX_LEI}


def test_a_position_with_an_lei_whose_figi_has_no_majority_keeps_it(db):
    add_idmap(db, "US0000000011", figi="BBG0000LONE1", name="Lone Co")
    add_position(db, "F", name="Lone Co", lei=STRAY_LEI, isin="US0000000011", pct=0.1)
    assert build_fund(db, "F")["pos"][0]["k"] == STRAY_LEI


def test_a_us_territory_reads_as_us_in_a_funds_positions_and_split(db):
    add_position(db, "F", name="Popular Inc", pct=0.6, country="PR")              # its securities row still says PR
    add_position(db, "F", name="Guam Bank", pct=0.4)
    db.execute("UPDATE positions SET country = 'GU' WHERE name = 'Guam Bank'")    # no securities row: the filing's country
    doc = build_fund(db, "F")
    assert [p["c"] for p in doc["pos"]] == ["US", "US"]
    assert doc["x"]["alloc"]["long"]["us_stock"] == pytest.approx(1.0) and doc["x"]["alloc"]["long"]["intl_stock"] == 0
    assert doc["x"]["region"]["north_america"] == pytest.approx(1.0) and doc["x"]["region"]["not_classified"] == 0
