import datetime as dt

import pytest

from pipeline import identify, net, store
from pipeline.identify import issuer_key, map_openfigi, pending, run
from tests.helpers import load

AAPL, GOOGL = "US0378331005", "US02079K3059"


def pos(series, n, **kw):
    row = dict(series_key=series, n=n, name="x", title=None, lei=None, cusip=None, isin=None, ticker=None,
               pct=0.01, value_usd=1.0, balance=1.0, unit="NS", asset_cat="EC", issuer_cat="CORP",
               country="US", deriv_cat=None)
    row.update(kw)
    return row


def insert(conn, rows):
    cols = list(rows[0])
    for r in rows:
        conn.execute(f"INSERT INTO positions({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                     [r[c] for c in cols])


@pytest.fixture
def db_with_positions(tmp_path):
    conn = store.connect(str(tmp_path / "t.db"))
    insert(conn, [
        pos("S1", 1, isin=AAPL, cusip="037833100"),                       # equity, ISIN preferred
        pos("S1", 2, cusip="02079K305"),                                   # equity, CUSIP only
        pos("S2", 1, isin=AAPL),                                           # duplicate id
        pos("S2", 2, asset_cat="DBT", issuer_cat="CORP", isin="US912828XYZ1"),   # bond: skipped
        pos("S2", 3, asset_cat="DBT", issuer_cat="RF", isin="US0000000002"),     # RF: mapped
        pos("S2", 4),                                                      # no identifiers: skipped
    ])
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    waits = []
    monkeypatch.setattr(identify, "_sleep", waits.append)
    return waits


def idrow(conn, id_, figi, mapped):
    conn.execute("INSERT INTO idmap(id, figi, mapped) VALUES(?,?,?)", (id_, figi, mapped))


def test_issuer_key_merges_share_classes():
    goog = {"lei": "5493006MHB84DD0ZWV18", "name": "Alphabet Inc Class C"}
    googl = {"lei": "5493006MHB84DD0ZWV18", "name": "Alphabet Inc Class A"}
    assert issuer_key(goog, None) == issuer_key(googl, None) == "5493006MHB84DD0ZWV18"


def test_issuer_key_fallbacks():
    assert issuer_key({"lei": "N/A", "name": "x"}, {"figi": "BBG000B9XRY4"}) == "F:BBG000B9XRY4"
    assert issuer_key({"lei": None, "name": "x"}, {"figi": None, "ticker": "XYZ"}) == "T:XYZ"
    assert issuer_key({"lei": "", "name": "Acme Holdings, Inc. Class A"}, None) == "N:ACME"


def test_issuer_key_name_never_empty():
    assert issuer_key({"lei": None, "name": "A Co."}, None) == "N:A CO"
    assert issuer_key({"lei": None, "name": "Inc"}, None) == "N:INC"


def test_map_openfigi_fixture(monkeypatch):
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None: load("openfigi_aapl_googl.json"))
    out = map_openfigi([("ID_ISIN", AAPL), ("ID_ISIN", GOOGL)], None)
    assert out[AAPL]["ticker"] == "AAPL" and out[AAPL]["figi"] == "BBG000B9XRY4"
    assert out[AAPL]["exch"] == "US" and out[GOOGL]["ticker"] == "GOOGL"


def test_budget_zero_maps_nothing(db_with_positions):
    assert run(db_with_positions, budget_s=0) == {"mapped": 0, "remaining": len(pending(db_with_positions, 10**6))}


def test_pending_skips_bonds_and_prefers_isin(db_with_positions):
    got = pending(db_with_positions, 100)
    assert set(got) == {("ID_ISIN", AAPL), ("ID_CUSIP", "02079K305"), ("ID_ISIN", "US0000000002")}
    assert len(got) == 3


def test_pending_skips_mapped_includes_stale_not_found(db_with_positions):
    today = dt.date.today()
    idrow(db_with_positions, AAPL, "BBG000B9XRY4", (today - dt.timedelta(days=400)).isoformat())  # found: kept
    idrow(db_with_positions, "02079K305", None, (today - dt.timedelta(days=5)).isoformat())       # fresh miss
    idrow(db_with_positions, "US0000000002", None, (today - dt.timedelta(days=31)).isoformat())   # old miss
    assert pending(db_with_positions, 100) == [("ID_ISIN", "US0000000002")]


def test_pending_limit(db_with_positions):
    assert len(pending(db_with_positions, 2)) == 2


def test_warning_writes_not_found(db_with_positions, monkeypatch):
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None:
                        [{"warning": "No identifier found."} for _ in payload])
    res = run(db_with_positions)
    assert res == {"mapped": 3, "remaining": 0}
    row = db_with_positions.execute("SELECT figi, mapped FROM idmap WHERE id=?", (AAPL,)).fetchone()
    assert row == (None, dt.date.today().isoformat())


def test_error_entry_writes_nothing(db_with_positions, monkeypatch):
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None:
                        [{"error": "Invalid idValue"} for _ in payload])
    res = run(db_with_positions)
    assert res == {"mapped": 0, "remaining": 3}
    assert db_with_positions.execute("SELECT COUNT(*) FROM idmap").fetchone()[0] == 0


def test_failed_batch_writes_nothing_and_stops(db_with_positions, monkeypatch):
    calls = []

    def boom(url, payload, headers=None):
        calls.append(len(payload))
        raise net.FetchError(500, url)

    monkeypatch.setattr(net, "post_json", boom)
    monkeypatch.setattr(identify, "BATCH_KEYLESS", 1)
    res = run(db_with_positions)
    assert res == {"mapped": 0, "remaining": 3, "stopped": "OpenFIGI request failed (500)"} and calls == [1]
    assert db_with_positions.execute("SELECT COUNT(*) FROM idmap").fetchone()[0] == 0


def test_run_writes_found_rows(db_with_positions, monkeypatch):
    def fake(url, payload, headers=None):
        return [{"data": [{"figi": "BBGX", "compositeFIGI": "BBGC", "ticker": "T", "name": "N", "exchCode": "US",
                           "marketSector": "Equity", "securityType": "Common Stock"}]} for _ in payload]

    monkeypatch.setattr(net, "post_json", fake)
    assert run(db_with_positions) == {"mapped": 3, "remaining": 0}
    row = db_with_positions.execute("SELECT figi, ticker, exch, mapped FROM idmap WHERE id=?", (AAPL,)).fetchone()
    assert row == ("BBGC", "T", "US", dt.date.today().isoformat())


def test_batch_sizes_and_key_header(monkeypatch, no_wait):
    seen = []

    def fake(url, payload, headers=None):
        seen.append((len(payload), headers))
        return [{"warning": "No identifier found."} for _ in payload]

    monkeypatch.setattr(net, "post_json", fake)
    jobs = [("ID_ISIN", f"US{i:010d}") for i in range(25)]
    map_openfigi(jobs, None)
    assert [n for n, _ in seen] == [10, 10, 5] and all("X-OPENFIGI-APIKEY" not in (h or {}) for _, h in seen)
    seen.clear()
    map_openfigi([("ID_ISIN", f"US{i:010d}") for i in range(250)], "k")
    assert [n for n, _ in seen] == [100, 100, 50]
    assert all(h["X-OPENFIGI-APIKEY"] == "k" for _, h in seen)


def test_pacing(monkeypatch, no_wait):
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None: [{"warning": "x"} for _ in payload])
    jobs = [("ID_ISIN", f"US{i:010d}") for i in range(25)]
    map_openfigi(jobs, None)
    assert no_wait == [2.5, 2.5]                 # between 3 requests
    no_wait.clear()
    map_openfigi(jobs, "k")
    assert no_wait == []                         # one batch of 100 → no wait
    map_openfigi([("ID_ISIN", f"US{i:010d}") for i in range(150)], "k")
    assert no_wait == [0.25]


def test_budget_checked_before_each_batch(db_with_positions, monkeypatch):
    clock = iter([0, 0, 10_000, 10_000, 10_000])
    monkeypatch.setattr(identify, "_now", lambda: next(clock))
    monkeypatch.setattr(identify, "BATCH_KEYLESS", 1)
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None: [{"warning": "x"} for _ in payload])
    res = run(db_with_positions, budget_s=100)
    assert res == {"mapped": 1, "remaining": 2}


def test_issuer_key_openfigi_names_merge_without_lei():
    a = issuer_key({"lei": None, "name": "x"}, {"name": "ALPHABET INC-CL C", "figi": "F1", "ticker": "GOOG"})
    b = issuer_key({"lei": "N/A", "name": "y"}, {"name": "ALPHABET INC-CL A", "figi": "F2", "ticker": "GOOGL"})
    assert a == b == "N:ALPHABET"


def test_issuer_key_fallthrough_never_empty():
    base = {"lei": None, "isin": None, "cusip": None, "series_key": "S1"}
    assert issuer_key({**base, "name": None, "title": "Some Title Corp", "n": 1}, None) == "N:SOME TITLE"
    for nm in (None, "", "---"):
        assert issuer_key({**base, "name": nm, "title": None, "isin": "US0378331005", "n": 1}, None) == "U:US0378331005"
    k1 = issuer_key({**base, "name": "", "title": "", "n": 1}, None)
    k2 = issuer_key({**base, "name": "", "title": "", "n": 2}, None)
    assert k1 != k2 and k1.startswith("U:")
    with pytest.raises(ValueError):
        issuer_key({"lei": None, "name": None}, None)


def test_normalize_real_names():
    assert issuer_key({"name": "Coca-Cola Co"}, None) == "N:COCA COLA"
    assert issuer_key({"name": "Berkshire Hathaway Inc Class B"}, None) == "N:BERKSHIRE HATHAWAY"
    assert issuer_key({"name": "Nestl\u00e9 SA"}, None) == "N:NESTLE"


def test_unknown_shape_is_retried(db_with_positions, monkeypatch):
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None: [{} for _ in payload])
    assert run(db_with_positions) == {"mapped": 0, "remaining": 3}


def test_us_listing_preferred_over_earlier_non_us(monkeypatch):
    resp = [{"data": [{"figi": "F_UA", "compositeFIGI": "C_UA", "ticker": "AAA", "exchCode": "UA"},
                      {"figi": "F_US", "compositeFIGI": "C_US", "ticker": "AAB", "exchCode": "US"}]}]
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None: resp)
    out = map_openfigi([("ID_ISIN", AAPL)], None)
    assert out[AAPL]["figi"] == "C_US" and out[AAPL]["ticker"] == "AAB"


def test_pending_skips_malformed_ids(tmp_path):
    conn = store.connect(str(tmp_path / "m.db"))
    insert(conn, [pos("S", 1, isin="BAD", cusip="037833100"),       # bad ISIN -> valid CUSIP
                  pos("S", 2, isin="N/A", cusip="12"),               # both bad
                  pos("S", 3, isin="us0378331005")])                 # lower case: malformed
    assert pending(conn, 10) == [("ID_CUSIP", "037833100")]
    conn.close()


def test_pending_puts_what_vti_and_vxus_hold_first(tmp_path):
    conn = store.connect(str(tmp_path / "p.db"))
    conn.execute("INSERT INTO tickers(ticker, series_key) VALUES ('VTI','S_US'),('VXUS','S_XUS')")
    insert(conn, [pos("S_OTHER", 1, isin="AA0000000001"),
                  pos("S_US", 1, isin="US0378331005"),
                  pos("S_XUS", 1, isin="ZZ0000000002"),
                  pos("S_OTHER", 2, isin="US0378331005"),              # held by both: still first
                  pos("S_OTHER", 3, cusip="000000AAA")])
    assert pending(conn, 10) == [("ID_ISIN", "US0378331005"), ("ID_ISIN", "ZZ0000000002"),
                                 ("ID_CUSIP", "000000AAA"), ("ID_ISIN", "AA0000000001")]
    assert pending(conn, 1) == [("ID_ISIN", "US0378331005")]
    conn.close()


def test_run_reports_why_it_stopped_only_on_a_fetch_error(db_with_positions, monkeypatch):
    monkeypatch.setattr(net, "post_json", lambda url, payload, headers=None: [{"warning": "none"} for _ in payload])
    assert "stopped" not in run(db_with_positions)
    monkeypatch.setattr(identify, "_now", iter([0, 5000]).__next__)         # the budget running out is not a failure
    assert "stopped" not in run(db_with_positions, budget_s=10)
