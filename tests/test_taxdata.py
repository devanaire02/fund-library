import logging
from datetime import date, timedelta

import pytest

from pipeline import net, store, taxdata
from pipeline.taxdata import doc, tcr_rows, ttm_yield, yields_refresh

TODAY = date(2026, 12, 19)


def daily_rows(days, close, divs, end=TODAY):
    """One row per calendar day, oldest first; divs maps 'days before the last row' to a dividend."""
    return [{"date": (end - timedelta(days=i)).isoformat() + "T00:00:00.000Z", "close": close,
             "divCash": divs.get(i, 0.0)} for i in range(days, -1, -1)]


def trading_rows(days, close, divs, end=TODAY):
    rows = daily_rows(days, close, divs, end)
    return [r for r in rows if date.fromisoformat(r["date"][:10]).weekday() < 5 or r["divCash"]]


@pytest.fixture
def db(tmp_path):
    return store.connect(str(tmp_path / "t.db"))


def add_return(conn, class_id, years, before, after, filed="2026-04-24"):
    conn.execute("INSERT OR REPLACE INTO returns VALUES(?,?,?,?,?)", (class_id, years, before, after, filed))


def add_ticker(conn, ticker, series, class_id):
    conn.execute("INSERT OR REPLACE INTO tickers(ticker, series_key, class_id) VALUES(?,?,?)", (ticker, series, class_id))


def seed_taxmix(conn, n, monkeypatch=None, extra=None):
    funds = {}
    for i in range(n):
        t = f"T{i:03d}"
        add_ticker(conn, t, f"S{i:03d}", f"C{i:03d}")
        funds[t] = {"qdi": 0.9, "year": 2025, "src": "https://x", "checked": "2026-12-19"}
    funds.update(extra or {})
    if monkeypatch is not None:
        monkeypatch.setattr(taxdata, "load_taxmix", lambda: funds)
    return funds


def test_ttm_yield():
    rows = daily_rows(days=400, close=100.0, divs={30: 0.25, 120: 0.25, 210: 0.25, 300: 0.25})
    assert ttm_yield(rows) == pytest.approx(0.01)


def test_ttm_yield_short_history():
    assert ttm_yield(daily_rows(days=200, close=100.0, divs={})) is None


def test_ttm_yield_trading_days_only():
    rows = trading_rows(400, 100.0, {30: 0.5, 120: 0.5, 400: 9.0})
    assert len(rows) < 300
    assert ttm_yield(rows) == pytest.approx(0.01)   # the day-400 dividend is outside the window


def test_ttm_yield_unsorted_and_bad_close():
    rows = list(reversed(daily_rows(400, 100.0, {10: 1.0})))
    assert ttm_yield(rows) == pytest.approx(0.01)
    bad = daily_rows(400, 100.0, {})
    bad[-1]["close"] = 0
    assert ttm_yield(bad) is None
    assert ttm_yield([]) is None


def test_tcr_rows(db):
    add_return(db, "C1", 5, before=0.10, after=0.09)
    assert tcr_rows(db)["C1"]["tcr"]["5"] == pytest.approx(0.0090909, rel=1e-4)


def test_tcr_rows_omits_missing_period_and_class(db):
    add_return(db, "C1", 1, 0.10, 0.09, "2026-01-01")
    add_return(db, "C1", 5, 0.10, None, "2026-05-01")
    add_return(db, "C1", 10, 0.08, 0.07, "2026-03-01")
    add_return(db, "C2", 5, None, 0.05)
    out = tcr_rows(db)
    assert set(out["C1"]["tcr"]) == {"1", "10"}
    assert out["C1"]["d"] == "2026-03-01"
    assert "C2" not in out


def test_tcr_rows_leaves_out_unknown_periods(db):
    add_return(db, "C1", 1, 0.10, 0.09, "2026-01-01")
    add_return(db, "C1", 5, -1.0, -0.79, "2026-05-01")
    add_return(db, "C2", 5, -1.0, -0.79, "2026-05-01")
    out = tcr_rows(db)
    assert set(out["C1"]["tcr"]) == {"1"}
    assert out["C1"]["d"] == "2026-01-01"
    assert "C2" not in out


def test_tcr_rows_logs_count_left_out(db, caplog):
    add_return(db, "C1", 1, 0.10, 0.09)
    add_return(db, "C1", 5, -1.0, -0.79)
    add_return(db, "C2", 5, 14.31, 0.1226)
    with caplog.at_level("INFO", logger="pipeline.taxdata"):
        tcr_rows(db)
    assert "tax cost ratio: 2 of 3 pairs left out" in caplog.text


def test_doc_survives_an_impossible_return(db, monkeypatch):
    monkeypatch.setattr(taxdata, "load_taxmix", lambda: {})
    add_return(db, "C1", 1, 0.10, 0.09)
    add_return(db, "C1", 5, -1.0, -0.79)
    out = doc(db)
    assert set(out["C1"]["tcr"]) == {"1"}


def test_doc_applies_mix_to_every_class_of_series_and_omits_missing(db, monkeypatch):
    add_ticker(db, "AAA", "S1", "C1")
    add_ticker(db, "AAAX", "S1", "C2")
    add_ticker(db, "ZZZ", "S9", "C9")
    monkeypatch.setattr(taxdata, "load_taxmix", lambda: {
        "AAA": {"qdi": 0.94, "ftc_pct": 0.0, "year": 2025, "src": "https://s", "checked": "2026-12-19"},
        "GONE": {"qdi": 0.5, "year": 2025, "src": "x", "checked": "2026-12-19"}})
    out = doc(db)
    assert set(out) == {"C1", "C2"}
    assert out["C1"]["mix"] == out["C2"]["mix"]
    assert out["C1"]["mix"] == {"qdi": 0.94, "ftc_pct": 0.0, "year": 2025, "src": "https://s", "checked": "2026-12-19"}
    assert "ltcg" not in out["C1"]["mix"] and "s199a" not in out["C1"]["mix"]
    assert taxdata.last_skipped == 1


def test_doc_includes_tcr_and_yield(db, monkeypatch):
    monkeypatch.setattr(taxdata, "load_taxmix", lambda: {})
    add_return(db, "C1", 5, 0.10, 0.09, "2026-04-24")
    db.execute("INSERT INTO yields(class_id,ticker,ttm_yield,asof) VALUES('C1','AAA',0.0128,'2026-12-18')")
    db.execute("INSERT INTO yields(class_id,ticker,ttm_yield,asof) VALUES('C2','BBB',0.02,'2026-12-18')")
    db.execute("INSERT INTO yields(class_id,ticker,checked) VALUES('C3','CCC','2026-12-18')")
    out = doc(db)
    assert out["C1"]["d"] == "2026-04-24" and out["C1"]["tcr"]["5"] > 0
    assert out["C1"]["yld"] == 0.0128 and out["C1"]["yld_asof"] == "2026-12-18"
    assert out["C2"] == {"yld": 0.02, "yld_asof": "2026-12-18"}
    assert "C3" not in out


def test_yields_need_key(db, monkeypatch):
    seed_taxmix(db, 3, monkeypatch)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: pytest.fail("no request without a key"))
    assert yields_refresh(db, None) == 0
    assert yields_refresh(db, "") == 0


def test_yields_round_robin_limit(db, monkeypatch):
    seed_taxmix(db, 60, monkeypatch)
    calls = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: calls.append(url) or daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", max_requests=25, today=TODAY)
    assert len(calls) == 25
    assert all(u.startswith("https://api.tiingo.com/tiingo/daily/T") for u in calls)
    assert "startDate=" + (TODAY - timedelta(days=400)).isoformat() in calls[0]


def test_yields_skip_recent_and_oldest_first(db, monkeypatch):
    seed_taxmix(db, 4, monkeypatch)
    db.execute("INSERT INTO yields VALUES('C000','T000',0.01,'2026-12-10','2026-12-10',2)")   # fresh: skip
    db.execute("INSERT INTO yields VALUES('C001','T001',0.01,'2026-10-01','2026-10-01',2)")   # oldest
    db.execute("INSERT INTO yields VALUES('C002','T002',0.01,'2026-11-01','2026-11-01',2)")
    # T003 has no row: first
    seen = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: seen.append(url.split("/daily/")[1].split("/")[0]) or daily_rows(400, 50.0, {}))
    assert yields_refresh(db, "k", today=TODAY) == 3
    assert seen == ["T003", "T001", "T002"]
    row = db.execute("SELECT class_id, ticker, asof FROM yields WHERE class_id='T003' OR ticker='T003'").fetchone()
    assert row == ("C003", "T003", TODAY.isoformat())


def test_yields_error_and_none_still_count_and_continue(db, monkeypatch):
    seed_taxmix(db, 3, monkeypatch)
    n = {"c": 0}

    def fake(url, **k):
        n["c"] += 1
        if n["c"] == 1:
            raise net.FetchError(404, url)
        if n["c"] == 2:
            return daily_rows(100, 50.0, {})   # short history -> None
        return daily_rows(400, 50.0, {5: 0.5})
    monkeypatch.setattr(net, "get_json", fake)
    assert yields_refresh(db, "k", max_requests=3, today=TODAY) == 1
    assert n["c"] == 3


def test_key_never_stored_or_logged(db, monkeypatch, caplog):
    seed_taxmix(db, 2, monkeypatch)
    seen = {}
    monkeypatch.setattr(net, "get_json", lambda url, **k: seen.update(k) or daily_rows(400, 50.0, {5: 0.5}))
    with caplog.at_level(logging.DEBUG):
        yields_refresh(db, "SECRETKEY123", today=TODAY)
    assert seen["headers"] == {"Authorization": "Token SECRETKEY123"}
    assert "SECRETKEY123" not in caplog.text
    dump = repr(db.execute("SELECT * FROM yields").fetchall())
    assert "SECRETKEY123" not in dump
    assert set(r[0] for r in db.execute("SELECT name FROM pragma_table_info('yields')")) == {"class_id", "ticker", "ttm_yield", "asof", "checked", "method"}


def _cap(monkeypatch, fn):
    seen = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: seen.append((url, k)) or fn(url, k))
    return seen


def test_yield_requests_are_single_attempt(db, monkeypatch):
    seed_taxmix(db, 2, monkeypatch)
    seen = _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", today=TODAY)
    assert all(k["attempts"] == 1 for _, k in seen)


def test_429_stops_the_run(db, monkeypatch):
    seed_taxmix(db, 5, monkeypatch)

    def boom(u, k):
        raise net.FetchError(429, u)
    seen = _cap(monkeypatch, boom)
    assert yields_refresh(db, "k", today=TODAY) == 0
    assert len(seen) == 1


def test_failures_do_not_starve_the_rest(db, monkeypatch):
    seed_taxmix(db, 6, monkeypatch)
    bad = {"T000", "T001", "T002"}

    def fn(u, k):
        if u.split("/daily/")[1].split("/")[0] in bad:
            raise net.FetchError(404, u)
        return daily_rows(400, 50.0, {5: 0.5})
    _cap(monkeypatch, fn)
    assert yields_refresh(db, "k", max_requests=3, today=TODAY) == 0      # the three bad ones use the budget
    assert yields_refresh(db, "k", max_requests=3, today=TODAY) == 3      # next run reaches the rest
    assert db.execute("SELECT count(*) FROM yields WHERE ttm_yield IS NOT NULL").fetchone()[0] == 3


def test_failure_keeps_earlier_yield_and_asof(db, monkeypatch):
    seed_taxmix(db, 1, monkeypatch)
    db.execute("INSERT INTO yields VALUES('C000','T000',0.02,'2026-09-01','2026-09-01',2)")

    def boom(u, k):
        raise net.FetchError(404, u)
    _cap(monkeypatch, boom)
    yields_refresh(db, "k", today=TODAY)
    assert db.execute("SELECT ttm_yield, asof, checked FROM yields").fetchone() == (0.02, "2026-09-01", TODAY.isoformat())


def test_stale_last_price_keeps_old_yield(db, monkeypatch):
    seed_taxmix(db, 1, monkeypatch)
    db.execute("INSERT INTO yields VALUES('C000','T000',0.02,'2026-09-01','2026-09-01',2)")
    _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {5: 0.5}, end=TODAY - timedelta(days=11)))
    assert yields_refresh(db, "k", today=TODAY) == 0
    assert db.execute("SELECT ttm_yield, asof, checked FROM yields").fetchone() == (0.02, "2026-09-01", TODAY.isoformat())


def test_asof_is_last_price_date(db, monkeypatch):
    seed_taxmix(db, 1, monkeypatch)
    end = TODAY - timedelta(days=3)
    _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {5: 0.5}, end=end))
    assert yields_refresh(db, "k", today=TODAY) == 1
    assert db.execute("SELECT asof, checked FROM yields").fetchone() == (end.isoformat(), TODAY.isoformat())


def test_checked_exactly_30_days_is_fresh_31_is_not(db, monkeypatch):
    seed_taxmix(db, 2, monkeypatch)
    db.execute("INSERT INTO yields VALUES('C000','T000',0.01,'x',?,2)", ((TODAY - timedelta(days=30)).isoformat(),))
    db.execute("INSERT INTO yields VALUES('C001','T001',0.01,'x',?,2)", ((TODAY - timedelta(days=31)).isoformat(),))
    seen = _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", today=TODAY)
    assert [u.split("/daily/")[1].split("/")[0] for u, _ in seen] == ["T001"]


def test_each_class_fetched_once(db, monkeypatch):
    add_ticker(db, "AAA", "S1", "C1")
    add_ticker(db, "BBB", "S1", "C1")
    monkeypatch.setattr(taxdata, "load_taxmix", lambda: {"AAA": {}, "BBB": {}})
    seen = _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", today=TODAY)
    assert len(seen) == 1


def test_second_run_picks_up_what_first_skipped(db, monkeypatch):
    seed_taxmix(db, 5, monkeypatch)
    seen = _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", max_requests=3, today=TODAY)
    yields_refresh(db, "k", max_requests=3, today=TODAY)
    assert len(seen) == 5 and len({u for u, _ in seen}) == 5


def test_ttm_boundaries():
    # dividend on the last row's date counts
    assert ttm_yield(daily_rows(400, 100.0, {0: 1.0})) == pytest.approx(0.01)
    # the window runs back from the latest payout: 350 days before it is outside, 349 inside
    assert ttm_yield(daily_rows(400, 100.0, {10: 1.0, 360: 1.0})) == pytest.approx(0.01)
    assert ttm_yield(daily_rows(400, 100.0, {10: 1.0, 359: 1.0})) == pytest.approx(0.02)
    # a latest payout 380 days before the last row still counts, 381 is stale
    assert ttm_yield(daily_rows(400, 100.0, {380: 1.0})) == pytest.approx(0.01)
    assert ttm_yield(daily_rows(400, 100.0, {381: 1.0})) == 0.0
    # span of 300 days is enough, 299 is not
    assert ttm_yield(daily_rows(300, 100.0, {})) == 0.0
    assert ttm_yield(daily_rows(299, 100.0, {})) is None


def dated_rows(close, payouts, end=date(2026, 12, 18), days=400):
    """trading_rows with dividends given by ISO date."""
    return trading_rows(days, close, {(end - date.fromisoformat(d)).days: v for d, v in payouts.items()}, end=end)


def test_ttm_yield_quarterly_leaves_out_last_december():
    rows = dated_rows(70.0, {"2025-12-22": 0.60, "2026-03-20": 0.30, "2026-06-19": 0.30,
                             "2026-09-18": 0.30, "2026-12-16": 0.60})
    assert ttm_yield(rows) == pytest.approx((0.30 + 0.30 + 0.30 + 0.60) / 70)


def test_ttm_yield_monthly_counts_twelve_payouts():
    payouts = {f"2026-{m:02d}-01": 0.25 for m in range(1, 13)}
    payouts["2025-12-01"] = 0.25
    assert ttm_yield(dated_rows(50.0, payouts)) == pytest.approx(12 * 0.25 / 50)


def test_ttm_yield_annual_counts_one_december():
    assert ttm_yield(dated_rows(100.0, {"2025-12-15": 2.0, "2026-12-14": 2.4})) == pytest.approx(0.024)


def test_ttm_yield_stale_payout_is_zero():
    assert ttm_yield(dated_rows(100.0, {"2025-11-01": 2.0}, days=450)) == 0.0


def add_fee(conn, class_id, net_er):
    conn.execute("INSERT OR REPLACE INTO fees(class_id, net) VALUES(?,?)", (class_id, net_er))


def add_yield(conn, class_id, ticker, y, asof="2026-12-18"):
    conn.execute("INSERT OR REPLACE INTO yields(class_id, ticker, ttm_yield, asof, checked) VALUES(?,?,?,?,?)",
                 (class_id, ticker, y, asof, asof))


def seed_series(db, monkeypatch, ers, y=0.0110):
    """One series; class A carries the taxmix ticker and the measured yield. ers: class id -> net expense ratio or None."""
    for cid, er in ers.items():
        add_ticker(db, "T" + cid, "S1", cid)
        add_fee(db, cid, er)
    monkeypatch.setattr(taxdata, "load_taxmix", lambda: {"TA": {"year": 2025, "src": "https://x", "checked": "2026-12-19"}})
    add_yield(db, "A", "TA", y)


def test_sibling_yield_adjusted_by_expense(db, monkeypatch):
    seed_series(db, monkeypatch, {"A": 0.0003, "B": 0.0004})
    out = doc(db)
    assert out["B"]["yld"] == pytest.approx(0.0109)
    assert out["B"]["yld_asof"] == "2026-12-18"
    assert out["B"]["yfrom"] == "A"


def test_sibling_yield_never_negative(db, monkeypatch):
    seed_series(db, monkeypatch, {"A": 0.0003, "B": 0.0200}, y=0.0050)
    assert doc(db)["B"]["yld"] == 0


def test_measured_class_has_no_yfrom(db, monkeypatch):
    seed_series(db, monkeypatch, {"A": 0.0003, "B": 0.0004})
    out = doc(db)
    assert out["A"]["yld"] == 0.0110 and "yfrom" not in out["A"]


def test_no_sibling_yield_without_both_expense_ratios(db, monkeypatch):
    seed_series(db, monkeypatch, {"A": 0.0003, "B": None, "C": 0.0004})
    db.execute("DELETE FROM fees WHERE class_id = 'C'")
    out = doc(db)
    assert "yld" not in out["B"] and "yfrom" not in out["B"]
    assert "yld" not in out["C"] and "yfrom" not in out["C"]
    add_fee(db, "A", None)
    add_fee(db, "C", 0.0004)
    out = doc(db)
    assert out["A"]["yld"] == 0.0110      # the measured class keeps its own yield
    assert "yld" not in out["C"]


def test_sibling_keeps_its_own_measured_yield(db, monkeypatch):
    seed_series(db, monkeypatch, {"A": 0.0003, "B": 0.0004})
    add_yield(db, "B", "TB", 0.0200, "2026-12-01")
    out = doc(db)
    assert out["B"]["yld"] == 0.0200 and out["B"]["yld_asof"] == "2026-12-01" and "yfrom" not in out["B"]


def add_checked(conn, i, days_ago, method, y=0.01):
    day = (TODAY - timedelta(days=days_ago)).isoformat()
    conn.execute("INSERT INTO yields(class_id, ticker, ttm_yield, asof, checked, method) VALUES(?,?,?,?,?,?)",
                 (f"C{i:03d}", f"T{i:03d}", y, day, day, method))


def _asked(seen):
    return [u.split("/daily/")[1].split("/")[0] for u, _ in seen]


@pytest.mark.parametrize("days_ago, method, due", [(1, None, True), (1, 1, True), (1, 2, False), (40, 2, True)])
def test_due_by_age_or_method(db, monkeypatch, days_ago, method, due):
    seed_taxmix(db, 1, monkeypatch)
    add_checked(db, 0, days_ago, method)
    seen = _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", today=TODAY)
    assert _asked(seen) == (["T000"] if due else [])


def test_old_method_goes_ahead_of_merely_old(db, monkeypatch):
    seed_taxmix(db, 4, monkeypatch)
    add_checked(db, 0, 90, 2)
    add_checked(db, 1, 1, None)
    add_checked(db, 2, 40, 2)
    add_checked(db, 3, 5, None)
    seen = _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {}))
    yields_refresh(db, "k", today=TODAY)
    assert _asked(seen) == ["T003", "T001", "T000", "T002"]


def test_stored_yield_records_the_method(db, monkeypatch):
    seed_taxmix(db, 1, monkeypatch)
    _cap(monkeypatch, lambda u, k: daily_rows(400, 50.0, {5: 0.5}))
    yields_refresh(db, "k", today=TODAY)
    assert db.execute("SELECT method FROM yields").fetchone() == (taxdata.YIELD_METHOD,) == (2,)


def test_failed_recompute_keeps_the_old_yield_and_stays_due(db, monkeypatch):
    seed_taxmix(db, 1, monkeypatch)
    add_checked(db, 0, 5, None, y=0.0457)

    def boom(u, k):
        raise net.FetchError(404, u)
    seen = _cap(monkeypatch, boom)
    yields_refresh(db, "k", today=TODAY)
    yields_refresh(db, "k", today=TODAY + timedelta(days=1))
    assert len(seen) == 2
    assert db.execute("SELECT ttm_yield, method FROM yields").fetchone() == (0.0457, None)
    assert doc(db)["C000"]["yld"] == 0.0457     # still published until a recompute succeeds


def test_failed_recomputes_do_not_starve_the_rest(db, monkeypatch):
    seed_taxmix(db, 6, monkeypatch)
    for i in range(3):
        add_checked(db, i, 5, None)     # these will fail
        add_checked(db, i + 3, 40, 2)   # merely old

    def fn(u, k):
        if u.split("/daily/")[1].split("/")[0] < "T003":
            raise net.FetchError(404, u)
        return daily_rows(400, 50.0, {5: 0.5})
    _cap(monkeypatch, fn)
    assert yields_refresh(db, "k", max_requests=3, today=TODAY) == 0
    assert yields_refresh(db, "k", max_requests=3, today=TODAY + timedelta(days=1)) == 3
