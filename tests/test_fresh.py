import json
from datetime import date

import pytest

from pipeline import fresh, net, store
from pipeline.fresh import check, refresh, to_positions
from pipeline.rollup import all_funds, build_fund
from tests.helpers import load

TODAY = date(2026, 12, 19)
AAPL_LEI = "HWUPKR0MPOU8FGXBT394"


@pytest.fixture
def db():
    return store.connect(":memory:")


def ti(layer="issuer", weights=None, n=None, asof="2026-12-17", name="Test ETF"):
    """A TickerInside fund file: `weights` are fractions; with none given, 10 holdings of 10% each."""
    weights = weights if weights is not None else [0.1] * 10
    d = {"ticker": "TST", "name": name, "page_url": "https://tickerinside.com/etf/tst/", "source_layer": layer,
         "as_of": "2026-12-18", "holdings_as_of": asof, "identifiers": {"series_id": "S_TST", "class_id": "C_TST"},
         "holdings": {f"T{i}": round(w * 100, 6) for i, w in enumerate(weights)}}
    if n is not None:
        d["positions"] = n
    return d


def sec_doc(asof="2026-09-30", n=10, long_total=1.0, pos=None):
    d = {"s": "S_TST", "n": "Test ETF", "asof": asof, "x": {"alloc": {"long": {"cash": 0.0, "us_stock": long_total}}}}
    if pos is not None:
        d["pos"] = pos
    else:
        d["n_stock"] = n
    return d


def add_fund(db, key, name=None, report_date="2026-09-30"):
    db.execute("INSERT OR REPLACE INTO funds(series_key, name, lei, net_assets, report_date, filed, form, accession, url) "
               "VALUES (?,?,?,?,?,?,?,?,?)", (key, name or key, None, 5e9, report_date, "2026-11-24", "NPORT-P", "acc", "https://sec/" + key))


def add_sec_position(db, series, n, name, pct, country="US", ticker=None):
    db.execute("INSERT INTO positions(series_key, n, name, ticker, pct, asset_cat, issuer_cat, country) VALUES (?,?,?,?,?,?,?,?)",
               (series, n, name, ticker, pct, "EC", "CORP", country))


def add_etf(db, ticker, series, class_id=None, kind="etf"):
    db.execute("INSERT INTO tickers(ticker, series_key, class_id, kind) VALUES (?,?,?,?)", (ticker, series, class_id, kind))


def add_security(db, key, ticker, country="US", lei=None, sector=None, name=None):
    db.execute("INSERT INTO securities(key, name, ticker, lei, sector, country) VALUES (?,?,?,?,?,?)", (key, name, ticker, lei, sector, country))


def accept_fresh(db, series, file, accepted=1):
    db.execute("INSERT OR REPLACE INTO fresh(series_key, asof, url, n, payload, checked, accepted, reason) VALUES (?,?,?,?,?,?,?,?)",
               (series, file["holdings_as_of"], file["page_url"], len(file["holdings"]), json.dumps(file), "2026-12-19", accepted, "ok"))


# ---- check ----

def test_accepts_newer_issuer_file():
    ok, why = check(load("tickerinside_arty.json"), sec_doc(asof="2026-09-30", n=65), TODAY)
    assert ok, why


def test_rejects_sec_layer():
    assert check(ti(layer="sec_nport"), sec_doc(), TODAY)[0] is False


def test_rejects_bad_sum():
    assert check(ti(weights=[0.3, 0.3]), sec_doc(n=2), TODAY)[0] is False


def test_rejects_count_jump():
    assert check(ti(n=300), sec_doc(n=65), TODAY)[0] is False


def test_rejects_stale():
    assert check(ti(asof="2026-11-01"), None, TODAY)[0] is False


def test_date_window_is_ten_days_back_and_five_ahead():
    assert check(ti(asof="2026-12-09"), None, TODAY)[0] is True
    assert check(ti(asof="2026-12-08"), None, TODAY)[0] is False
    assert check(ti(asof="2026-12-24"), None, TODAY)[0] is True
    assert check(ti(asof="2026-12-25"), None, TODAY)[0] is False


def test_must_be_strictly_later_than_the_sec_version():
    assert check(ti(asof="2026-12-17"), sec_doc(asof="2026-12-17"), TODAY)[0] is False
    assert check(ti(asof="2026-12-17"), sec_doc(asof="2026-12-16"), TODAY)[0] is True


def test_sum_rule_is_skipped_for_leveraged_funds():
    assert check(ti(weights=[0.3, 0.3]), sec_doc(n=2, long_total=1.8), TODAY)[0] is True      # SEC long total above 1.10
    assert check(ti(weights=[0.3, 0.3], name="ProShares UltraPro QQQ"), sec_doc(n=2), TODAY)[0] is True
    assert check(ti(weights=[0.3, 0.3], name="Direxion Daily 3X Bull"), None, TODAY)[0] is True
    assert check(ti(weights=[0.3, 0.3], name="Short Inverse Fund"), None, TODAY)[0] is True
    assert check(ti(weights=[0.3, 0.3]), None, TODAY)[0] is False


def test_count_rule_uses_positions_else_holdings_and_falls_back_to_pos_rows():
    assert check(ti(), sec_doc(n=20), TODAY)[0] is True and check(ti(), sec_doc(n=21), TODAY)[0] is False   # 10 of 20 / 21
    assert check(ti(), sec_doc(n=5), TODAY)[0] is True and check(ti(), sec_doc(n=4), TODAY)[0] is False
    rows = [{"a": "stock"}] * 12 + [{"a": "bond"}] * 50
    assert check(ti(), sec_doc(pos=rows), TODAY)[0] is True
    assert check(ti(), sec_doc(pos=[{"a": "stock"}] * 30), TODAY)[0] is False


# ---- to_positions ----

def test_to_positions_us_key(db):
    add_security(db, "N:APPLE", "AAPL", lei=AAPL_LEI, sector="technology", name="Apple Inc")
    pos = to_positions({"holdings": {"AAPL": 6.5}}, db)
    assert len(pos) == 1 and pos[0]["key"] == "N:APPLE" and pos[0]["pct"] == pytest.approx(0.065) and pos[0]["asset_cat"] == "EC"


def test_to_positions_normalizes_class_tickers(db):
    add_security(db, "N:BERKSHIRE", "BRK/B")
    assert to_positions({"holdings": {"BRK.B": 1.0}}, db)[0]["key"] == "N:BERKSHIRE"


def test_to_positions_foreign_key_needs_the_country(db):
    add_security(db, "N:TSMC", "2330", country="TW")
    add_security(db, "N:OTHER", "2330", country="JP")
    p = to_positions({"holdings": {"2330.TW": 4.0, "2330.JP": 1.0}}, db)
    assert [x["key"] for x in p] == ["N:TSMC", "N:OTHER"]


def test_to_positions_pfd_is_other(db):
    add_security(db, "N:BANK", "BAC")
    p = to_positions({"holdings": {"BAC.PFD": 0.5, "BAC": 1.0}}, db)
    assert p[0]["asset_cat"] == "EP" and p[0]["key"] == "N:BANK" and p[1]["asset_cat"] == "EC"


def test_to_positions_unknown_key(db):
    p = to_positions({"holdings": {"ZZZZ": 1.0, "9999.TW": 1.0, "123A": 0.5}}, db)
    assert [x["key"] for x in p] == ["T:ZZZZ", "T:9999.TW", "T:123A"]
    assert p[0]["country"] is None and p[1]["country"] == "TW"


def test_to_positions_ambiguous_match_prefers_lei_else_unknown(db):
    add_security(db, "N:A1", "DUP")
    add_security(db, "N:A2", "DUP", lei=AAPL_LEI)
    add_security(db, "N:B1", "TWO")
    add_security(db, "N:B2", "TWO")
    p = to_positions({"holdings": {"DUP": 1.0, "TWO": 1.0}}, db)
    assert [x["key"] for x in p] == ["N:A2", "T:TWO"]


# ---- refresh ----

def stub(monkeypatch, files):
    calls = []

    def fake(url, **kw):
        calls.append(url)
        v = files[url.rsplit("/", 1)[1].split(".json")[0].upper()]
        if isinstance(v, int):
            raise net.FetchError(v, url)
        return v
    monkeypatch.setattr(net, "get_json", fake)
    return calls


def test_refresh_stores_verdicts_and_a_404(db, monkeypatch):
    add_etf(db, "ZZZ", "S_Z")       # no file: 404
    add_etf(db, "AAA", "S_ARTY")
    add_etf(db, "BBB", "S_ARTY")    # a second ticker of the same series is not fetched
    add_etf(db, "VTSAX", "S_ARTY", kind="mf")
    add_fund(db, "S_ARTY", report_date="2026-09-30")
    for i in range(1, 66):
        add_sec_position(db, "S_ARTY", i, f"Co {i}", 0.015)
    calls = stub(monkeypatch, {"AAA": load("tickerinside_arty.json"), "ZZZ": 404})
    assert refresh(db, today=TODAY) == {"fetched": 2, "accepted": 1}
    assert calls == ["https://tickerinside.com/api/v1/fund/aaa.json", "https://tickerinside.com/api/v1/fund/zzz.json"]
    z = db.execute("SELECT accepted, reason, payload, checked FROM fresh WHERE series_key = 'S_Z'").fetchone()
    assert z == (0, "404", None, "2026-12-19")
    a = db.execute("SELECT asof, url, n, accepted, reason, checked FROM fresh WHERE series_key = 'S_ARTY'").fetchone()
    assert a == ("2026-12-17", "https://tickerinside.com/etf/arty/", 50, 1, "ok", "2026-12-19")
    assert json.loads(db.execute("SELECT payload FROM fresh WHERE series_key = 'S_ARTY'").fetchone()[0])["holdings"]["AVGO"] == 5.7714


def test_refresh_rejection_and_other_errors_are_stored(db, monkeypatch):
    add_etf(db, "AAA", "S_A")
    add_etf(db, "BBB", "S_B")
    stub(monkeypatch, {"AAA": ti(layer="sec_nport"), "BBB": 503})
    assert refresh(db, today=TODAY) == {"fetched": 2, "accepted": 0}
    assert dict(db.execute("SELECT series_key, accepted FROM fresh")) == {"S_A": 0, "S_B": 0}
    assert "sec_nport" in db.execute("SELECT reason FROM fresh WHERE series_key = 'S_A'").fetchone()[0]
    assert db.execute("SELECT reason FROM fresh WHERE series_key = 'S_B'").fetchone()[0] == "fetch failed: 503"


def test_refresh_stops_at_the_budget(db, monkeypatch):
    add_etf(db, "AAA", "S_A")
    calls = stub(monkeypatch, {"AAA": ti()})
    assert refresh(db, budget_s=0, today=TODAY) == {"fetched": 0, "accepted": 0} and calls == []


def test_refresh_writes_fees_only_when_absent(db, monkeypatch):
    add_etf(db, "AAA", "S_A", class_id="C_AAA")
    file = {**ti(), "identifiers": {"series_id": "S_A", "class_id": "C_NEW"}, "expense_ratio": 0.47, "expense_ratio_gross": 0.5,
            "expense_ratio_as_of": "2026-07-27", "expense_ratio_filing_url": "https://sec/f/"}
    stub(monkeypatch, {"AAA": file})
    refresh(db, today=TODAY)
    row = db.execute("SELECT gross, net, filed, url, src FROM fees WHERE class_id = 'C_AAA'").fetchone()
    assert row == (0.005, 0.0047, "2026-07-27", "https://sec/f/", "tickerinside")   # the tickers table's class, not the file's
    assert db.execute("SELECT 1 FROM fees WHERE class_id = 'C_NEW'").fetchone() is None
    db.execute("UPDATE fees SET net = 0.001, src = 'sec_rr' WHERE class_id = 'C_AAA'")
    refresh(db, today=TODAY)
    assert db.execute("SELECT net, src FROM fees WHERE class_id = 'C_AAA'").fetchone() == (0.001, "sec_rr")
    # a ticker with no class in the tickers table falls back to the file's
    add_etf(db, "BBB", "S_B")
    stub(monkeypatch, {"AAA": file, "BBB": file})
    refresh(db, today=TODAY)
    assert db.execute("SELECT src FROM fees WHERE class_id = 'C_NEW'").fetchone() == ("tickerinside",)


# ---- build_fund ----

def arty_db(db, with_sec=True):
    add_security(db, "N:BROADCOM", "AVGO", sector="technology", name="Broadcom Inc")
    add_security(db, "N:TSMC", "2330", country="TW", sector="technology", name="TSMC")
    if with_sec:
        add_fund(db, "S_ARTY", name="iShares Future AI & Tech ETF")
        add_sec_position(db, "S_ARTY", 1, "Old Co", 0.9)
    file = load("tickerinside_arty.json")
    for line in file["holdings"]:                        # the file's other companies, so that its lines can be matched
        code, _, market = line.partition(".")
        if line not in ("AVGO", "2330.TW"):
            add_security(db, f"N:{line}", code, country=market or "US")
    accept_fresh(db, "S_ARTY", file)


def test_build_fund_prefers_fresh_and_keeps_alt(db):
    arty_db(db)
    doc = build_fund(db, "S_ARTY", today=TODAY)
    assert doc["src"] == "tickerinside" and doc["alt"]["src"] == "sec_nport"
    assert doc["alt"] == {"asof": "2026-09-30", "src": "sec_nport", "url": "https://sec/S_ARTY"}
    assert doc["asof"] == "2026-12-17" and doc["filed"] == "2026-12-18" and doc["url"] == "https://tickerinside.com/etf/arty/"
    assert doc["na"] == 5e9 and doc["n"] == "iShares Future AI & Tech ETF"
    assert next(p for p in doc["pos"] if p["k"] == "N:BROADCOM")["p"] == pytest.approx(0.057714)
    assert not any(p["n"] == "Old Co" for p in doc["pos"] if "n" in p)
    assert build_fund(db, "S_ARTY", use_fresh=False)["src"] == "sec_nport"


def test_build_fund_fresh_without_sec_fund(db):
    arty_db(db, with_sec=False)
    add_etf(db, "ARTY", "S_ARTY")
    doc = build_fund(db, "S_ARTY", today=TODAY)
    assert doc["src"] == "tickerinside" and doc["alt"] is None and doc["na"] is None
    assert doc["n"] == "iShares Future AI & Tech ETF" and doc["x"]["alloc"]["long"]["cash"] == pytest.approx(0.0106, abs=1e-5)
    assert [s for s, _ in all_funds(db, TODAY)] == ["S_ARTY"]
    with pytest.raises(KeyError):
        build_fund(db, "S_ARTY", use_fresh=False)


def test_unaccepted_fresh_is_ignored(db):
    arty_db(db)
    db.execute("UPDATE fresh SET accepted = 0")
    assert build_fund(db, "S_ARTY", today=TODAY)["src"] == "sec_nport"


def test_fresh_document_has_no_identifiers(db):
    arty_db(db)
    text = json.dumps(build_fund(db, "S_ARTY", today=TODAY))
    ids = load("tickerinside_arty.json")["identifiers"]
    for k, v in ids.items():
        if isinstance(v, str) and k not in ("series_id", "asset_type", "exchange"):
            assert v not in text, k


# ---- fix round 1 ----

def test_stale_or_not_newer_accepted_file_never_overrides_sec(db):
    arty_db(db)
    assert build_fund(db, "S_ARTY", today=TODAY)["src"] == "tickerinside"
    assert build_fund(db, "S_ARTY", today=date(2026, 12, 27))["src"] == "tickerinside"  # exactly 10 days
    # 20 days old
    assert build_fund(db, "S_ARTY", today=date(2027, 1, 6))["src"] == "sec_nport"
    # SEC report newer than the file
    db.execute("UPDATE funds SET report_date = '2026-12-17'")
    assert build_fund(db, "S_ARTY", today=TODAY)["src"] == "sec_nport"
    db.execute("UPDATE funds SET report_date = '2026-12-31'")
    assert build_fund(db, "S_ARTY", today=TODAY)["src"] == "sec_nport"


def test_transient_error_keeps_accepted_row_and_404_clears_it(db, monkeypatch):
    add_etf(db, "AAA", "S_ARTY")
    accept_fresh(db, "S_ARTY", load("tickerinside_arty.json"))
    stub(monkeypatch, {"AAA": 503})
    refresh(db, today=date(2026, 12, 20))
    assert db.execute("SELECT accepted, reason, checked, payload IS NOT NULL FROM fresh").fetchone() == (1, "fetch failed: 503", "2026-12-20", 1)
    stub(monkeypatch, {"AAA": 404})
    refresh(db, today=date(2026, 12, 21))
    assert db.execute("SELECT accepted, reason, payload FROM fresh").fetchone() == (0, "404", None)


def test_status_none_is_plain_fetch_failed(db, monkeypatch):
    add_etf(db, "AAA", "S_A")

    def boom(url, **kw):
        raise net.FetchError(None, url)
    monkeypatch.setattr(net, "get_json", boom)
    refresh(db, today=TODAY)
    assert db.execute("SELECT reason, accepted FROM fresh").fetchone() == ("fetch failed", 0)


def test_all_funds_skips_untracked_fresh_series(db):
    arty_db(db, with_sec=False)
    assert list(all_funds(db, TODAY)) == []
    add_etf(db, "ARTY", "S_ARTY", kind="mf")
    assert list(all_funds(db, TODAY)) == []
    db.execute("UPDATE tickers SET kind = 'etf'")
    assert [s for s, _ in all_funds(db, TODAY)] == ["S_ARTY"]


def test_big_unlisted_remainder_is_partial(db):
    arty_db(db, with_sec=False)
    assert build_fund(db, "S_ARTY", today=TODAY)["partial"] is False
    f = ti(weights=[0.1, 0.2], name="Direxion 3X Bull")
    f["holdings_as_of"] = "2026-12-17"
    accept_fresh(db, "S_LEV", f)
    assert build_fund(db, "S_LEV", today=TODAY)["partial"] is True


def test_refresh_rejects_when_the_sec_build_fails(db, monkeypatch):
    add_etf(db, "AAA", "S_A")
    add_fund(db, "S_A")
    add_sec_position(db, "S_A", 1, "Foo", 0.5)
    db.execute("UPDATE positions SET pct = 'oops'")
    stub(monkeypatch, {"AAA": ti()})
    assert refresh(db, today=TODAY) == {"fetched": 1, "accepted": 0}
    assert db.execute("SELECT accepted, reason FROM fresh").fetchone()[1].startswith("sec build failed")


def test_refresh_goes_never_checked_then_oldest_first(db, monkeypatch):
    for t, s in (("AAA", "S_A"), ("BBB", "S_B"), ("CCC", "S_C")):
        add_etf(db, t, s)
    db.execute("INSERT INTO fresh(series_key, checked, accepted, reason) VALUES ('S_A', '2026-12-18', 0, 'x')")
    db.execute("INSERT INTO fresh(series_key, checked, accepted, reason) VALUES ('S_B', '2026-12-10', 0, 'x')")
    calls = stub(monkeypatch, {"AAA": ti(), "BBB": ti(), "CCC": ti()})
    refresh(db, today=TODAY)
    assert [c.rsplit("/", 1)[1] for c in calls] == ["ccc.json", "bbb.json", "aaa.json"]


def test_leveraged_name_match_ignores_ultra_short():
    f = ti(weights=[0.3, 0.3])
    assert check({**f, "name": "PIMCO Ultra-Short Bond ETF"}, None, TODAY)[0] is False
    assert check({**f, "name": "Ultra Short Income"}, None, TODAY)[0] is False
    assert check({**f, "name": "ProShares Ultra QQQ"}, None, TODAY)[0] is True
    assert check({**f, "name": "Fund 2x Daily"}, None, TODAY)[0] is True


def test_payload_keeps_only_series_and_class_ids(db, monkeypatch):
    add_etf(db, "AAA", "S_ARTY")
    stub(monkeypatch, {"AAA": load("tickerinside_arty.json")})
    refresh(db, today=TODAY)
    ids = json.loads(db.execute("SELECT payload FROM fresh").fetchone()[0])["identifiers"]
    assert set(ids) == {"series_id", "class_id"}


# ---- politeness (final review) ----

def test_each_fetch_is_a_single_attempt(db, monkeypatch):
    add_etf(db, "AAA", "S_A")
    seen = []

    def fake(url, **kw):
        seen.append(kw)
        return ti()
    monkeypatch.setattr(net, "get_json", fake)
    refresh(db, today=TODAY)
    assert seen == [{"attempts": 1}]


def test_a_429_stops_the_run(db, monkeypatch):
    for t, s in (("AAA", "S_A"), ("BBB", "S_B"), ("CCC", "S_C")):
        add_etf(db, t, s)
    calls = stub(monkeypatch, {"AAA": ti(), "BBB": 429, "CCC": ti()})
    out = refresh(db, today=TODAY)
    assert [c.rsplit("/", 1)[1] for c in calls] == ["aaa.json", "bbb.json"]          # CCC is left for tomorrow
    assert out["fetched"] == 2 and "429" in out["stopped"]
    assert db.execute("SELECT reason FROM fresh WHERE series_key = 'S_B'").fetchone()[0] == "fetch failed: 429"


def test_other_errors_do_not_stop_the_run_or_report_stopped(db, monkeypatch):
    add_etf(db, "AAA", "S_A")
    add_etf(db, "BBB", "S_B")
    calls = stub(monkeypatch, {"AAA": 503, "BBB": ti()})
    assert "stopped" not in refresh(db, today=TODAY) and len(calls) == 2


def test_a_404_is_not_asked_again_for_seven_days(db, monkeypatch):
    add_etf(db, "ZZZ", "S_Z")
    add_etf(db, "AAA", "S_A")
    stub(monkeypatch, {"ZZZ": 404, "AAA": ti()})
    refresh(db, today=date(2026, 12, 12))
    calls = stub(monkeypatch, {"ZZZ": 404, "AAA": ti()})
    refresh(db, today=date(2026, 12, 18))                      # 6 days on: ZZZ is skipped, AAA is asked
    assert [c.rsplit("/", 1)[1] for c in calls] == ["aaa.json"]
    assert db.execute("SELECT checked FROM fresh WHERE series_key = 'S_Z'").fetchone()[0] == "2026-12-12"
    calls = stub(monkeypatch, {"ZZZ": 404, "AAA": ti()})
    refresh(db, today=date(2026, 12, 19))                      # 7 days on: asked again
    assert sorted(c.rsplit("/", 1)[1] for c in calls) == ["aaa.json", "zzz.json"]


def test_twenty_failures_in_a_row_stop_the_run(db, monkeypatch):
    for i in range(30):
        add_etf(db, f"T{i:02d}", f"S_{i:02d}")
    calls = stub(monkeypatch, {f"T{i:02d}": 503 for i in range(30)})
    out = refresh(db, today=TODAY)
    assert len(calls) == 20 and out["fetched"] == 20 and "20" in out["stopped"]


def test_a_success_or_a_404_resets_the_failure_count(db, monkeypatch):
    for i in range(30):
        add_etf(db, f"T{i:02d}", f"S_{i:02d}")
    files = {f"T{i:02d}": 503 for i in range(30)}
    files["T10"], files["T11"] = ti(), 404          # 10 failures, a success, then a 404, then 18 more: never 20 in a row
    files["T25"] = ti()
    calls = stub(monkeypatch, files)
    out = refresh(db, today=TODAY)
    assert len(calls) == 30 and "stopped" not in out


# ---- every ticker a company is listed under (live fix 4) ------------------------------------

GOOG_LEI = "5493006MHB84DD0ZWV18"
AMZN_LEI = "ZXTILKJKG63JELOEG630"
OTHER_LEI = "549300OTHERLEI000011"
FANUC_LEI = "353800YIGTW1ZZSMFS09"


def hold(db, series, isin, lei=None, name="Co", country="US"):
    n = db.execute("SELECT COALESCE(MAX(n), 0) + 1 FROM positions WHERE series_key = ?", (series,)).fetchone()[0]
    db.execute("INSERT INTO positions(series_key, n, name, lei, isin, pct, asset_cat, issuer_cat, country) VALUES (?,?,?,?,?,?,?,?,?)",
               (series, n, name, lei, isin, 0.01, "EC", "CORP", country))


def figi(db, isin, figi_, ticker, name, exch="US"):
    db.execute("INSERT INTO idmap(id, figi, ticker, name, exch, mapped) VALUES (?,?,?,?,?,'2026-12-19')", (isin, figi_, ticker, name, exch))


def securities(db, monkeypatch):
    from pipeline import classify
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    classify.build_securities(db)


def keys(db, *lines):
    return [p["key"] for p in to_positions({"holdings": {t: 1.0 for t in lines}}, db)]


def test_goog_resolves_to_alphabet_through_its_listings(db, monkeypatch):
    figi(db, "US02079K3059", "BBG009S39JX6", "GOOGL", "ALPHABET INC-CL A")
    figi(db, "US02079K1079", "BBG009S3NB30", "GOOG", "ALPHABET INC-CL C")
    for s in ("F1", "F2", "F3"):
        hold(db, s, "US02079K3059", GOOG_LEI, "Alphabet Inc Class A")
    hold(db, "F1", "US02079K1079", GOOG_LEI, "Alphabet Inc Class C")
    hold(db, "F4", "US02079K1079", None, "Alphabet Inc Class C")             # no LEI: it maps through its FIGI
    securities(db, monkeypatch)
    assert db.execute("SELECT key, ticker FROM securities").fetchall() == [(GOOG_LEI, "GOOGL")]   # one preferred listing
    assert keys(db, "GOOG", "GOOGL") == [GOOG_LEI, GOOG_LEI]


def test_a_ticker_two_companies_carry_goes_to_the_one_with_most_positions(db, monkeypatch):
    figi(db, "US0231351067", "BBG000BVPV84", "AMZN", "AMAZON.COM INC")
    figi(db, "US0231359999", "BBG000ZZZZ01", "AMZN", "AMAZON COM INC")      # another security a filer tied to its own LEI
    for i in range(9):
        hold(db, f"F{i}", "US0231351067", AMZN_LEI, "Amazon.com Inc")
    hold(db, "F9", "US0231359999", OTHER_LEI, "Amazon.com Inc")
    securities(db, monkeypatch)
    rows = db.execute("SELECT key, ticker, lei IS NOT NULL FROM securities ORDER BY key").fetchall()
    assert rows == [("549300OTHERLEI000011", "AMZN", 1), (AMZN_LEI, "AMZN", 1)]   # both carry AMZN and an LEI
    assert keys(db, "AMZN") == [AMZN_LEI]


def test_a_ticker_split_evenly_stays_unmatched(db, monkeypatch):
    figi(db, "US0000000AA1", "BBG0000EVEN1", "EVEN", "EVEN ONE")
    figi(db, "US0000000BB2", "BBG0000EVEN2", "EVEN", "EVEN TWO")
    for s in ("F1", "F2"):
        hold(db, s, "US0000000AA1", AMZN_LEI)
        hold(db, s, "US0000000BB2", OTHER_LEI)
    securities(db, monkeypatch)
    assert keys(db, "EVEN") == ["T:EVEN"]


def test_short_of_two_thirds_the_lei_rule_decides(db, monkeypatch):
    figi(db, "US0000000AA1", "BBG0000SPLT1", "SPLT", "SPLIT ONE")
    figi(db, "US0000000BB2", None, "SPLT", "SPLIT TWO CO")
    for s in ("F1", "F2", "F3"):
        hold(db, s, "US0000000AA1", AMZN_LEI)
    for s in ("F4", "F5"):
        hold(db, s, "US0000000BB2", None, "Split Two Co")                 # no LEI: keyed by name
    securities(db, monkeypatch)
    assert sorted(k for (k,) in db.execute("SELECT key FROM securities")) == ["N:SPLIT TWO", AMZN_LEI]
    assert keys(db, "SPLT") == [AMZN_LEI]                                   # 3 of 5 is no majority: the LEI-bearing one


def test_a_stale_securities_row_does_not_block_the_listed_company(db, monkeypatch):
    figi(db, "US0231351067", "BBG000BVPV84", "AMZN", "AMAZON.COM INC")
    hold(db, "F1", "US0231351067", AMZN_LEI, "Amazon.com Inc")
    add_security(db, OTHER_LEI, "AMZN", lei=OTHER_LEI)                        # an old row whose positions are gone
    securities(db, monkeypatch)                                              # two rows with AMZN and an LEI: was ambiguous
    assert keys(db, "AMZN") == [AMZN_LEI]


def test_a_plain_line_is_a_us_listing_and_code_xx_a_foreign_one(db, monkeypatch):
    figi(db, "CA8672241079", "BBG000BCC4L6", "SU", "SUNCOR ENERGY INC")
    figi(db, "FR0000121972", "BBG000BCBFS1", "SU", "SCHNEIDER ELECTRIC SE", exch="FP")
    hold(db, "F1", "CA8672241079", "549300W70ZOQK1UO4W81", "Suncor Energy Inc", "CA")
    for s in ("F2", "F3", "F4"):
        hold(db, s, "FR0000121972", "969500A1YF1XUYYXS284", "Schneider Electric SE", "FR")
    securities(db, monkeypatch)
    assert keys(db, "SU", "SU.FR") == ["549300W70ZOQK1UO4W81", "969500A1YF1XUYYXS284"]


# Covers idmap rows that hold the home listing (OpenFIGI's answer had no US line, or a later change stores the home line).
# Today identify._pick keeps the US line when there is one, so most foreign ordinaries hold only a US OTC line: see the
# companion test below, which pins that documented limitation.
@pytest.mark.parametrize("code, exch, line", [("6954", "JT", "6954.JP"), ("700", "HK", "700.HK"), ("005930", "KS", "005930.KR"),
                                              ("2330", "TT", "2330.TW"), ("SIE", "GY", "SIE.DE"), ("ABBN", "SE", "ABBN.CH")])
def test_a_home_market_line_resolves_through_its_listing(db, monkeypatch, code, exch, line):
    figi(db, "US3119002024", "BBG000BGHPX4", "FANUY", "FANUC CORP-UNSP ADR")
    figi(db, "JP3802400006", "BBG000BM1BV4", code, "FANUC CORP", exch=exch)
    for s in ("F1", "F2", "F3"):
        hold(db, s, "US3119002024", FANUC_LEI, "Fanuc Corp ADR", "JP")
    hold(db, "F4", "JP3802400006", FANUC_LEI, "Fanuc Corp", "JP")
    securities(db, monkeypatch)
    assert db.execute("SELECT ticker FROM securities").fetchone() == ("FANUY",)     # the US ADR is the preferred listing
    p = to_positions({"holdings": {line: 8.9, code + ".NO": 1.0}}, db)
    assert [(x["key"], x["country"]) for x in p] == [(FANUC_LEI, line[-2:]), ("T:" + code + ".NO", "NO")]


def test_an_otc_only_idmap_row_leaves_the_home_market_line_unmatched(db, monkeypatch):
    """The documented limitation: idmap kept the US OTC line of the Tokyo ordinary, so 6954 on JP is never stored."""
    figi(db, "US3119002024", "BBG000BGHPX4", "FANUY", "FANUC CORP-UNSP ADR")
    figi(db, "JP3802400006", "BBG000BM1C22", "FANUF", "FANUC CORP", exch="US")
    for s in ("F1", "F2", "F3"):
        hold(db, s, "US3119002024", FANUC_LEI, "Fanuc Corp ADR", "JP")
    hold(db, "F4", "JP3802400006", FANUC_LEI, "Fanuc Corp", "JP")
    securities(db, monkeypatch)
    assert sorted(db.execute("SELECT ticker, country FROM listings")) == [("FANUF", "US"), ("FANUY", "US")]
    assert keys(db, "6954.JP", "FANUF") == ["T:6954.JP", FANUC_LEI]


def filed_by(db, series, cik):
    db.execute("INSERT OR REPLACE INTO funds(series_key, accession) VALUES (?, ?)", (series, "acc-" + series))
    db.execute("INSERT OR REPLACE INTO filings(accession, series_key, cik) VALUES (?, ?, ?)", ("acc-" + series, series, cik))


def test_one_familys_many_series_do_not_swing_a_ticker(db, monkeypatch):
    figi(db, "US0231351067", "BBG000BVPV84", "AMZN", "AMAZON.COM INC")
    figi(db, "US0231359999", "BBG000ZZZZ01", "AMZN", "AMAZON COM INC")
    for i in range(9):                                                     # nine registrants hold Amazon
        filed_by(db, f"R{i}", str(100 + i))
        hold(db, f"R{i}", "US0231351067", AMZN_LEI, "Amazon.com Inc")
    for i in range(40):                                                    # one registrant's 40 series hold the other one
        filed_by(db, f"FAM{i}", "7")
        hold(db, f"FAM{i}", "US0231359999", OTHER_LEI, "Amazon.com Inc")
    securities(db, monkeypatch)
    assert sorted(db.execute("SELECT key, n FROM listings")) == [(OTHER_LEI, 1), (AMZN_LEI, 9)]
    assert keys(db, "AMZN") == [AMZN_LEI]


def test_an_unknown_market_competes_for_a_plain_line_only_without_a_us_listing(db, monkeypatch):
    figi(db, "US0000000AL1", "BBG0000ALVUS", "ALV", "AUTOLIV INC")
    figi(db, "DE0008404005", "BBG0000ALVDE", "ALV", "ALLIANZ SE", exch="Q9")    # an exchange code not in the map
    for s in ("F1", "F2"):
        hold(db, s, "US0000000AL1", AMZN_LEI, "Autoliv Inc")
    for s in ("F3", "F4", "F5", "F6", "F7"):
        hold(db, s, "DE0008404005", OTHER_LEI, "Allianz SE", "DE")
    figi(db, "XS0000000099", "BBG0000ONLY1", "ONLY", "ONLY CO", exch="Q9")
    hold(db, "F8", "XS0000000099", FANUC_LEI, "Only Co", "LU")
    securities(db, monkeypatch)
    assert keys(db, "ALV", "ONLY") == [AMZN_LEI, FANUC_LEI]    # the US listing; an unknown market when nothing else


def test_a_failure_in_the_unmatched_count_never_fails_the_fresh_layer(db, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("bad holdings")
    monkeypatch.setattr(fresh, "unmatched", boom)
    caplog.set_level("INFO", logger="pipeline.fresh")
    assert refresh(db, today=TODAY) == {"fetched": 0, "accepted": 0}
    assert "unmatched" in caplog.text and "bad holdings" in caplog.text


def test_refresh_logs_the_lines_left_unmatched(db, monkeypatch, caplog):
    add_security(db, "N:APPLE", "AAPL", lei=AAPL_LEI)
    accept_fresh(db, "S_A", {**ti(), "holdings": {"AAPL": 6.0, "ZZZZ": 1.5, "9999.TW": 0.5}})
    accept_fresh(db, "S_B", {**ti(), "holdings": {"AAPL": 2.0, "BAD": "x"}})
    accept_fresh(db, "S_C", {**ti(), "holdings": {"YYYY": 90.0}}, accepted=0)          # not accepted: not counted
    assert fresh.unmatched(db) == (2, 4, pytest.approx(0.02), pytest.approx(0.10))
    caplog.set_level("INFO", logger="pipeline.fresh")
    refresh(db, today=TODAY)
    assert "fresh: 2 of 4 lines unmatched (20.0% of weight)" in caplog.text


# ---- a fresher file replaces the SEC filing only when its companies can be matched ----

def split_db(db, holdings, with_positions=True):
    """A fund with an SEC filing, AAPL the one company known, and an accepted file of `holdings` (percent)."""
    add_fund(db, "S_TST")
    if with_positions:
        add_sec_position(db, "S_TST", 1, "Old Co", 0.9)
    add_security(db, "N:APPLE", "AAPL", lei=AAPL_LEI, sector="technology", name="Apple Inc")
    accept_fresh(db, "S_TST", {**ti(), "holdings": holdings})


@pytest.mark.parametrize("holdings", [{"AAPL": 96.0, "ZZZZ": 4.0},
                                      {"AAPL": 95.0, "ZZZZ": 5.0},                            # "at most 5%"
                                      {"AAPL": 96.0, "ZZZZ": 4.0, "YYYY": -30.0}])            # positive weights only
def test_a_fresh_file_with_few_unmatched_lines_is_used(db, holdings):
    split_db(db, holdings)
    assert build_fund(db, "S_TST", today=TODAY)["src"] == "tickerinside"


@pytest.mark.parametrize("holdings", [{"AAPL": 94.0, "ZZZZ": 6.0}, {"AAPL": 94.0, "ZZZZ.PFD": 6.0},
                                      {"AAPL": 47.0, "9999.TW": 3.0},                         # a share of the stock weight
                                      {"AAPL": 94.0, "ZZZZ": 6.0, "YYYY": -30.0}])            # a short line offsets nothing
def test_a_fresh_file_with_too_many_unmatched_lines_leaves_the_sec_version(db, holdings):
    split_db(db, holdings)
    doc = build_fund(db, "S_TST", today=TODAY)
    assert doc == build_fund(db, "S_TST", use_fresh=False)
    assert (doc["src"], doc["asof"], doc["url"], doc["alt"]) == ("sec_nport", "2026-09-30", "https://sec/S_TST", None)


@pytest.mark.parametrize("with_fund", [False, True])
def test_without_sec_positions_the_fresh_file_is_used_whatever_it_matches(db, with_fund):
    if with_fund:
        split_db(db, {"AAPL": 40.0, "ZZZZ": 60.0}, with_positions=False)
    else:
        accept_fresh(db, "S_TST", {**ti(), "holdings": {"ZZZZ": 60.0, "YYYY": 40.0}})
    assert build_fund(db, "S_TST", today=TODAY)["src"] == "tickerinside"


def test_a_company_keyed_by_its_ticker_counts_as_matched(db):
    split_db(db, {"AAPL": 50.0, "ONLY": 50.0})
    add_security(db, "T:ONLY", "ONLY")
    assert build_fund(db, "S_TST", today=TODAY)["src"] == "tickerinside"


@pytest.mark.parametrize("weight, kept", [(6.0, 1), (4.0, 0)])
def test_the_build_logs_how_many_etfs_kept_their_sec_filing(db, caplog, weight, kept):
    split_db(db, {"AAPL": 100 - weight, "ZZZZ": weight})
    caplog.set_level("INFO", logger="pipeline.fresh")
    assert [s for s, _ in all_funds(db, TODAY)] == ["S_TST"]
    lines = [r.getMessage() for r in caplog.records if "kept their SEC filing" in r.getMessage()]
    assert lines == [f"fresh: {kept} ETFs kept their SEC filing (more than 5% of the fresh file's stock weight matched no company)"]
