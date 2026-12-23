import copy
import re

import pytest

from pipeline import classify, net, store
from pipeline.classify import (assign, build_securities, gleif_refresh, region_for, sector_for_sic,
                               sic_refresh, wikidata_refresh)
from tests.helpers import load, load_data

SECTORS = {"technology", "communication", "healthcare", "financials", "real_estate", "energy", "utilities",
           "consumer_defensive", "consumer_cyclical", "industrials", "materials"}
REGIONS = {"north_america", "latin_america", "united_kingdom", "europe_developed", "europe_emerging",
           "africa_middle_east", "japan", "australasia", "asia_developed", "asia_emerging", "not_classified"}

GOOG_LEI = "5493006MHB84DD0ZWV18"       # Alphabet's LEI: valid format, so both share classes key on it
MDT_LEI = "549300MEDTRONIC00012"        # fake LEI in the valid format: 18 letters/digits + 2 digits
TOYOTA_ISIN = "JP3633400001"


@pytest.fixture
def db(tmp_path):
    conn = store.connect(str(tmp_path / "t.db"))
    yield conn
    conn.close()


def add_security(db, key, **kw):
    row = dict(key=key, name=None, ticker=None, figi=None, lei=None, cik=None, sic=None, sector=None,
               country=None, region=None, size=None, style=None, wikidata_checked=None)
    row.update(kw)
    db.execute(f"INSERT INTO securities({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


_n = [0]


def add_position(db, series="S1", **kw):
    _n[0] += 1
    row = dict(series_key=series, n=_n[0], name="x", title=None, lei=None, cusip=None, isin=None, ticker=None,
               pct=0.01, value_usd=1.0, balance=1.0, unit="NS", asset_cat="EC", issuer_cat="CORP",
               country="US", deriv_cat=None)
    row.update(kw)
    db.execute(f"INSERT INTO positions({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def add_idmap(db, id_, ticker, name, exch="US", figi=None):
    db.execute("INSERT INTO idmap(id, figi, ticker, name, exch, mapped) VALUES(?,?,?,?,?,'2026-12-19')",
               (id_, figi, ticker, name, exch))


def set_gleif_country(db, lei, country):
    db.execute("INSERT OR REPLACE INTO gleif(lei, country, checked) VALUES(?,?,'2026-12-19')", (lei, country))


def field(db, key, col):
    row = db.execute(f"SELECT {col} FROM securities WHERE key=?", (key,)).fetchone()
    assert row is not None, key
    return row[0]


def sector_of(db, key): return field(db, key, "sector")
def country_of(db, key): return field(db, key, "country")
def region_of(db, key): return field(db, key, "region")


def key_of_ticker(db, ticker):
    return db.execute("SELECT key FROM securities WHERE ticker=?", (ticker,)).fetchone()[0]


class Clock:
    """Stand-in for classify._now: every reading is one second later."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


# ---- the brief's tests ------------------------------------------------------------------------

def test_sic_map():
    assert [sector_for_sic(s) for s in ("3674", "2834", "6798", "4911", "1311", "7372")] == \
           ["technology", "healthcare", "real_estate", "utilities", "energy", "technology"]
    assert sector_for_sic("9999") is None and sector_for_sic(None) is None


def test_fix_beats_sic(db):
    add_security(db, key=GOOG_LEI, ticker="GOOGL", sic="7370")
    assign(db)
    assert sector_of(db, GOOG_LEI) == "communication"


def test_country_prefers_gleif_headquarters(db):
    add_security(db, key=MDT_LEI, ticker="MDT", lei=MDT_LEI, country=None)
    add_position(db, lei=MDT_LEI, country="IE")
    set_gleif_country(db, MDT_LEI, "US")
    assign(db)
    assert (country_of(db, MDT_LEI), region_of(db, MDT_LEI)) == ("US", "north_america")


def test_country_falls_back_to_most_common_nport_country(db):
    add_security(db, key=MDT_LEI, lei=MDT_LEI)
    for c in ("IE", "IE", "US"):
        add_position(db, lei=MDT_LEI, country=c)
    assign(db)
    assert (country_of(db, MDT_LEI), region_of(db, MDT_LEI)) == ("IE", "europe_developed")


def test_regions():
    assert [region_for(c) for c in ("JP", "GB", "DE", "BR", "CN", "TW", "KR", "AU", "ZA", "PL", None)] == \
      ["japan", "united_kingdom", "europe_developed", "latin_america", "asia_emerging", "asia_developed",
       "asia_developed", "australasia", "africa_middle_east", "europe_emerging", "not_classified"]


def test_wikidata_toyota(monkeypatch, db):
    add_position(db, name="TOYOTA MOTOR CORP", isin=TOYOTA_ISIN, country="JP")
    add_idmap(db, TOYOTA_ISIN, "TM", "TOYOTA MOTOR CORP")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})        # company_tickers.json: nothing to add
    build_securities(db)
    result = copy.deepcopy(load("wikidata_toyota.json"))
    # the recorded result answers a query that did not ask for the ISIN back; ours does
    result["results"]["bindings"][0]["isin"] = {"type": "literal", "value": TOYOTA_ISIN}
    monkeypatch.setattr(net, "get_json", lambda *a, **k: result)
    wikidata_refresh(db)
    assign(db)
    assert sector_of(db, key_of_ticker(db, "TM")) == "consumer_cyclical"


def test_unknown_stays_none(db):
    add_security(db, key="N:OBSCURE", sic=None)
    assign(db)
    assert sector_of(db, "N:OBSCURE") is None
    assert country_of(db, "N:OBSCURE") is None and region_of(db, "N:OBSCURE") == "not_classified"


# ---- build_securities -------------------------------------------------------------------------

def test_build_groups_share_classes_and_picks_us_listing(monkeypatch, db):
    class_a, class_c, german = "US02079K3059", "US02079K1079", "US02079K1079X"
    for isin, name in ((class_a, "Alphabet Inc Class A"), (class_a, "Alphabet Inc Class A"),
                       (class_c, "Alphabet Inc Class C")):
        add_position(db, lei=GOOG_LEI, name=name, isin=isin)
    add_idmap(db, class_a, "GOOGL", "ALPHABET INC-CL A", exch="US", figi="BBG009S39JX6")
    add_idmap(db, class_c, "GOOG", "ALPHABET INC-CL C", exch="US", figi="BBG009S3NB30")
    add_position(db, lei=GOOG_LEI, name="Alphabet Inc", isin=german)
    add_idmap(db, german, "ABEA", "ALPHABET INC-CL A", exch="GR", figi="BBG000BBZZZ1")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: load("company_tickers.json"))
    assert build_securities(db) == 1
    rows = db.execute("SELECT key, name, ticker, figi, lei, cik FROM securities").fetchall()
    assert rows == [(GOOG_LEI, "Alphabet Inc Class A", "GOOGL", "BBG009S39JX6", GOOG_LEI, "1652044")]


def test_build_ignores_non_equity_and_is_repeatable(monkeypatch, db):
    add_position(db, lei=GOOG_LEI, name="Alphabet Inc Class A")
    add_position(db, name="A Bond", asset_cat="DBT", isin="US912828XYZ1")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: load("company_tickers.json"))
    assert build_securities(db) == 1
    db.execute("UPDATE securities SET sic='7370', sector='communication' WHERE key=?", (GOOG_LEI,))
    assert build_securities(db) == 1                                     # again: upsert, not duplicate
    assert db.execute("SELECT COUNT(*), MAX(sic), MAX(sector) FROM securities").fetchone() == (1, "7370", "communication")


def test_build_survives_a_failed_company_tickers_fetch(monkeypatch, db):
    add_position(db, lei=GOOG_LEI, name="Alphabet Inc Class A")

    def boom(url, **kw):
        raise net.FetchError(503, url)

    monkeypatch.setattr(net, "get_json", boom)
    assert build_securities(db) == 1
    assert field(db, GOOG_LEI, "cik") is None


# ---- refreshes (stubbed network) --------------------------------------------------------------

def test_sic_refresh_stores_sic_and_pads_cik(monkeypatch, db):
    add_security(db, key="K1", cik="320193")
    urls = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: urls.append(url) or {"sic": "3571"})
    assert sic_refresh(db) == 1
    assert urls == ["https://data.sec.gov/submissions/CIK0000320193.json"]
    assert field(db, "K1", "sic") == "3571"
    assert sic_refresh(db) == 0 and len(urls) == 1                      # done is done


def test_sic_refresh_zero_budget_makes_no_request(monkeypatch, db):
    add_security(db, key="K1", cik="320193")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: pytest.fail("no request expected"))
    assert sic_refresh(db, budget_s=0) == 0
    assert field(db, "K1", "sic") is None


def test_sic_refresh_stops_at_the_budget_and_continues_next_run(monkeypatch, db):
    for i in range(5):
        add_security(db, key=f"K{i}", cik=str(100 + i))
    monkeypatch.setattr(classify, "_now", Clock())
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {"sic": "7372"})
    assert sic_refresh(db, budget_s=3) == 2                              # clock reads: start=1, then 2, 3 -> stop
    monkeypatch.setattr(classify, "_now", Clock())
    assert sic_refresh(db, budget_s=100) == 3
    assert db.execute("SELECT COUNT(*) FROM securities WHERE sic IS NULL").fetchone()[0] == 0


def test_sic_refresh_one_failure_does_not_abort(monkeypatch, db):
    for i in range(3):
        add_security(db, key=f"K{i}", cik=str(100 + i))

    def fake(url, **k):
        if "CIK0000000101" in url:
            raise net.FetchError(500, url)
        return {"sic": "7372"}

    monkeypatch.setattr(net, "get_json", fake)
    assert sic_refresh(db) == 2
    assert field(db, "K1", "sic") is None                                # failed one is retried next run


def test_sic_refresh_marks_unknown_cik_or_blank_sic_as_done(monkeypatch, db):
    add_security(db, key="K1", cik="1")
    add_security(db, key="K2", cik="2")

    def fake(url, **k):
        if url.endswith("CIK0000000001.json"):
            raise net.FetchError(404, url)
        return {"sic": ""}

    monkeypatch.setattr(net, "get_json", fake)
    sic_refresh(db)
    assert field(db, "K1", "sic") == "" and field(db, "K2", "sic") == ""
    assert sector_for_sic("") is None


def test_gleif_refresh_stores_headquarters_country(monkeypatch, db):
    apple = "HWUPKR0MPOU8FGXBT394"
    add_security(db, key=apple, lei=apple)
    add_security(db, key=MDT_LEI, lei=MDT_LEI)                           # not in the response: asked once, no answer
    urls = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: urls.append(url) or load("gleif_apple.json"))
    assert gleif_refresh(db) == 2
    assert len(urls) == 1 and "api.gleif.org/api/v1/lei-records" in urls[0]
    assert apple in urls[0] and MDT_LEI in urls[0] and "200" in urls[0]
    assert dict(db.execute("SELECT lei, country FROM gleif").fetchall()) == {apple: "US", MDT_LEI: None}
    assert gleif_refresh(db) == 0 and len(urls) == 1
    assign(db)
    assert country_of(db, apple) == "US" and country_of(db, MDT_LEI) is None


def test_gleif_refresh_batches_of_200(monkeypatch, db):
    for i in range(450):
        lei = f"549300{i:012d}{i % 100:02d}"
        add_security(db, key=lei, lei=lei)
    sizes = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: sizes.append(url.count("549300")) or {"data": []})
    assert gleif_refresh(db) == 450
    assert sizes == [200, 200, 50]


def test_gleif_refresh_zero_budget_and_failure(monkeypatch, db):
    add_security(db, key=MDT_LEI, lei=MDT_LEI)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: pytest.fail("no request expected"))
    assert gleif_refresh(db, budget_s=0) == 0

    def boom(url, **k):
        raise net.FetchError(500, url)

    monkeypatch.setattr(net, "get_json", boom)
    assert gleif_refresh(db) == 0
    assert db.execute("SELECT COUNT(*) FROM gleif").fetchone()[0] == 0   # a failure records nothing


def test_wikidata_refresh_zero_budget_and_marks_checked(monkeypatch, db):
    add_position(db, name="TOYOTA MOTOR CORP", isin=TOYOTA_ISIN, country="JP")
    add_idmap(db, TOYOTA_ISIN, "TM", "TOYOTA MOTOR CORP")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: pytest.fail("no request expected"))
    assert wikidata_refresh(db, budget_s=0) == 0
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {"results": {"bindings": []}})
    assert wikidata_refresh(db) == 1                                     # asked, nothing found: checked, not retried
    assert field(db, key_of_ticker(db, "TM"), "wikidata_checked") is not None
    assert wikidata_refresh(db) == 0
    assign(db)
    assert sector_of(db, key_of_ticker(db, "TM")) is None


def test_wikidata_skips_securities_a_fix_or_sic_already_settles(monkeypatch, db):
    add_position(db, name="Has Sic", isin="US0000000001")
    add_position(db, name="Has Fix", isin="US0000000002")
    add_position(db, name="Unknown", isin="US0000000003")
    add_idmap(db, "US0000000002", "GOOGL", "Has Fix")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    db.execute("UPDATE securities SET sic='3674' WHERE name='Has Sic'")
    asked = []
    monkeypatch.setattr(net, "get_json", lambda url, **k: asked.append(url) or {"results": {"bindings": []}})
    assert wikidata_refresh(db) == 1
    assert "US0000000003" in asked[0] and "US0000000001" not in asked[0] and "US0000000002" not in asked[0]


def test_wikidata_batches_of_150_and_one_failed_batch_does_not_abort(monkeypatch, db):
    for i in range(160):
        add_position(db, name=f"Company {i:03d}", isin=f"XS{i:09d}0")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    calls = []

    def fake(url, **k):
        calls.append(url)
        if len(calls) == 1:
            raise net.FetchError(500, url)
        return {"results": {"bindings": []}}

    monkeypatch.setattr(net, "get_json", fake)
    assert wikidata_refresh(db) == 10                                    # first batch (150) failed: retried next run
    assert len(calls) == 2
    assert db.execute("SELECT COUNT(*) FROM securities WHERE wikidata_checked IS NULL").fetchone()[0] == 150


def test_wikidata_most_common_sector_wins(monkeypatch, db):
    add_position(db, name="Mixed Co", isin=TOYOTA_ISIN)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    qids = ["Q207652", "Q3246832", "Q57262255"]        # chemicals; personal care; consumer products distribution
    bindings = [{"isin": {"value": TOYOTA_ISIN}, "ind": {"value": f"http://www.wikidata.org/entity/{q}"}} for q in qids]
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {"results": {"bindings": bindings}})
    wikidata_refresh(db)
    assign(db)
    assert sector_of(db, db.execute("SELECT key FROM securities").fetchone()[0]) == "consumer_defensive"


# ---- the data files ---------------------------------------------------------------------------

def test_sic_file_shape_and_brief_ranges():
    ranges = load_data("sic_sectors.json")["ranges"]
    assert all(len(r) == 3 and 0 <= r[0] <= r[1] <= 9999 and r[2] in SECTORS for r in ranges)
    assert {r[2] for r in ranges} == SECTORS
    for want, codes in {"technology": (3570, 3579, 3670, 3679, 7370, 7379), "communication": (4800, 4899),
                        "healthcare": (2830, 2836, 8000, 8099), "financials": (6000, 6499),
                        "real_estate": (6500, 6553, 6798), "energy": (1300, 1399, 2900, 2999),
                        "utilities": (4900, 4949), "consumer_defensive": (2000, 2199, 5400, 5499),
                        "consumer_cyclical": (3710, 3716, 5500, 5999)}.items():
        assert all(sector_for_sic(f"{c:04d}") == want for c in codes), want
    assert sector_for_sic("3711") == "consumer_cyclical" and sector_for_sic(3674) == "technology"
    assert sector_for_sic("1000") == "materials" and sector_for_sic("3531") == "industrials"
    assert sector_for_sic("not a code") is None


def test_wikidata_industries_file():
    data = load_data("wikidata_industries.json")
    assert data["_about"] and len(data["map"]) >= 100
    assert all(re.fullmatch(r"Q\d+", q) and s in SECTORS for q, s in data["map"].items())
    assert data["map"]["Q190117"] == "consumer_cyclical"                 # automotive industry (the Toyota fixture)


def test_sector_fixes_file():
    data = load_data("sector_fixes.json")
    fixes = data["fixes"]
    assert "judgment" in data["_about"]
    assert all(s in SECTORS for s in fixes.values())
    assert {fixes[t] for t in ("GOOGL", "GOOG", "META")} == {"communication"}
    assert fixes["AMZN"] == fixes["TSLA"] == "consumer_cyclical"
    assert sum(1 for k in fixes if re.fullmatch(r"[A-Z.]{1,5}", k)) >= 20
    assert "GICS" not in str(data) and "Morningstar" not in str(data)


REVIEWED = {
    "5493000C01ZX7D35SD85": "financials",   # BRK/B
    "HCHV7422L5HDJZCRFL38": "healthcare",   # TMO
    "549300I4GMO6D34U1T02": "technology",   # LRCX
    "D71FAKCBLFS2O0RBPG08": "energy",   # WMB
    "529900YLDW34GJAO4J06": "healthcare",   # HUM
    "724500Y6DUVHQD6OXN27": "technology",   # ASMLF
    "5493001NTNQJDH60PM02": "consumer_cyclical",   # BABAF
}


def test_reviewed_sectors():
    fixes = classify._data("sector_fixes.json")["fixes"]
    assert {k: fixes.get(k) for k in REVIEWED} == REVIEWED


def test_regions_file():
    data = load_data("regions.json")
    regions = data["regions"]
    assert all(re.fullmatch(r"[A-Z]{2}", c) and r in REGIONS for c, r in regions.items())
    for c in "JP GB DE BR CN TW KR AU ZA PL IL US CA MX IN FR CH NL SE ES IT SA AE HK SG NZ TR".split():
        assert c in regions, c
    assert regions["IL"] == "africa_middle_east"
    assert set(regions.values()) >= REGIONS - {"not_classified"}


# ---- fix round 1 ------------------------------------------------------------------------------

@pytest.mark.parametrize("code, want", [
    ("1000", "materials"), ("1040", "materials"), ("1731", "industrials"), ("2800", "materials"),
    ("3310", "materials"), ("3530", "industrials"), ("3720", "industrials"), ("3861", "technology"),
    ("3944", "consumer_cyclical"), ("4011", "industrials"), ("4512", "industrials"), ("5211", "consumer_cyclical"),
    ("5311", "consumer_cyclical"), ("5331", "consumer_defensive"), ("5399", "consumer_defensive"),
    ("5812", "consumer_cyclical"), ("6311", "financials"), ("6770", "financials"), ("6900", "financials"),
    ("7011", "consumer_cyclical"), ("7389", "industrials"), ("7490", "industrials"), ("7600", "industrials"),
    ("7812", "communication"), ("7841", "communication"), ("8062", "healthcare"), ("8111", "industrials"),
    ("8300", "industrials"), ("8742", "industrials"), ("1100", "energy"), ("6798", "real_estate")])
def test_sic_spot_checks(code, want):
    assert sector_for_sic(code) == want


def test_sic_has_no_gap_of_ten_codes():
    ranges = load_data("sic_sectors.json")["ranges"]
    covered = lambda c: any(lo <= c <= hi for lo, hi, _ in ranges)
    run = 0
    for c in range(100, 9000):
        run = 0 if covered(c) else run + 1
        assert run < 10, f"no sector for the ten codes ending at {c:04d}"


def test_ticker_fix_needs_a_us_listing(monkeypatch, db):
    add_position(db, name="Some Foreign Co", isin="XS0000000010")
    add_idmap(db, "XS0000000010", "V", "Some Foreign Co", exch="LN")        # a London line that shares a US ticker
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    assign(db)
    assert sector_of(db, key_of_ticker(db, "V")) is None
    db.execute("UPDATE idmap SET exch='US'")
    build_securities(db)
    assign(db)
    assert sector_of(db, key_of_ticker(db, "V")) == "financials"


def test_issuer_key_fix_applies_to_any_listing(db):
    add_security(db, key="549300U41AUUVOAAOB37", ticker="XYZ")
    assign(db)
    assert sector_of(db, "549300U41AUUVOAAOB37") == "healthcare"


def test_wba_fix():
    assert load_data("sector_fixes.json")["fixes"]["WBA"] == "consumer_defensive"


def test_build_keeps_name_when_new_name_is_none(monkeypatch, db):
    add_security(db, key=GOOG_LEI, name="Alphabet Inc")
    add_position(db, lei=GOOG_LEI, name=None, title=None)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    assert field(db, GOOG_LEI, "name") == "Alphabet Inc"


@pytest.mark.parametrize("name, mutate", [
    ("sic_sectors.json", lambda d: d["ranges"].append([1, 2, "mining"])),
    ("wikidata_industries.json", lambda d: d["map"].update(Q1="gold")),
    ("sector_fixes.json", lambda d: d["fixes"].update(X="mining")),
    ("regions.json", lambda d: d["regions"].update(ZZ="mars"))])
def test_unknown_keys_in_data_files_are_refused(name, mutate):
    data = copy.deepcopy(load_data(name))
    mutate(data)
    with pytest.raises(ValueError):
        classify._check(name, data)


# ---- failure signals (final review) -----------------------------------------------------------

def test_progress_is_a_plain_count_that_knows_its_outage():
    p = classify.Progress(2, attempted=3, errors=1)
    assert p == 2 and p + 1 == 3 and not p.outage
    assert classify.Progress(0, attempted=3, errors=3).outage
    assert not classify.Progress(0).outage                                   # nothing tried


def test_sic_refresh_counts_failed_requests(monkeypatch, db):
    for i in range(3):
        add_security(db, key=f"K{i}", cik=str(100 + i))
    add_security(db, key="K9", cik="x")                                      # not a CIK: settled with no request

    def boom(url, **k):
        raise net.FetchError(503, url)

    monkeypatch.setattr(net, "get_json", boom)
    out = sic_refresh(db)
    assert out == 1 and (out.attempted, out.errors) == (3, 3) and out.outage
    monkeypatch.setattr(net, "get_json", lambda url, **k: {"sic": "7372"} if "CIK0000000101" not in url else (_ for _ in ()).throw(net.FetchError(500, url)))
    out = sic_refresh(db)
    assert (out.attempted, out.errors) == (3, 1) and not out.outage          # one miss in three is not an outage


def test_sic_404_is_an_answer_not_an_error(monkeypatch, db):
    add_security(db, key="K1", cik="1")
    monkeypatch.setattr(net, "get_json", lambda url, **k: (_ for _ in ()).throw(net.FetchError(404, url)))
    out = sic_refresh(db)
    assert out == 1 and out.errors == 0 and not out.outage


def test_gleif_refresh_counts_failed_batches(monkeypatch, db):
    for i in range(250):
        lei = f"549300{i:012d}{i % 100:02d}"
        add_security(db, key=lei, lei=lei)
    calls = []

    def fake(url, **k):
        calls.append(url)
        if len(calls) == 1:
            raise net.FetchError(500, url)
        return {"data": []}

    monkeypatch.setattr(net, "get_json", fake)
    out = gleif_refresh(db)
    assert out == 50 and (out.attempted, out.errors) == (2, 1) and not out.outage
    monkeypatch.setattr(net, "get_json", lambda url, **k: (_ for _ in ()).throw(net.FetchError(500, url)))
    assert gleif_refresh(db).outage


def test_wikidata_refresh_counts_failed_batches(monkeypatch, db):
    for i in range(10):
        add_position(db, name=f"Company {i:03d}", isin=f"XS{i:09d}0")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    monkeypatch.setattr(net, "get_json", lambda url, **k: (_ for _ in ()).throw(net.FetchError(500, url)))
    out = wikidata_refresh(db)
    assert out == 0 and (out.attempted, out.errors) == (1, 1) and out.outage


# ---- one company, one key (live fix 4) --------------------------------------------------------

CVX_LEI = "UXIATLMHWOTM2FM48A45"
STRAY_LEI = "549300STRAYLEI000099"


def listings(db):
    return sorted(db.execute("SELECT key, ticker, country, n FROM listings").fetchall(), key=lambda r: (r[0], r[1], r[2] or ""))


def test_build_securities_keys_a_remapped_position_as_the_rollup_does(monkeypatch, db):
    from pipeline import rollup
    for i, (lei, country) in enumerate([(CVX_LEI, "US")] * 5 + [(STRAY_LEI, "GB"), (None, "US")], start=1):
        isin = f"US1667641{i:02d}5"
        add_idmap(db, isin, "CVX", "CHEVRON CORP", figi="BBG000K4ND22")
        add_position(db, series=f"F{i}", name="Chevron Corp", lei=lei, isin=isin, country=country)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    assert build_securities(db) == 1                                      # one row: not one for the stray LEI or the name
    assert db.execute("SELECT key, ticker, lei FROM securities").fetchall() == [(CVX_LEI, "CVX", CVX_LEI)]
    db.execute("INSERT INTO funds(series_key, name, report_date) VALUES ('F6', 'Fund 6', '2026-09-30')")
    ctx = rollup._Ctx(db)
    stray = next(p for p in ctx.positions("F6"))
    assert rollup._key(ctx, stray) == CVX_LEI
    assign(db)                                                            # country: the most common the positions give
    db.execute("UPDATE securities SET sector = 'energy' WHERE key = ?", (CVX_LEI,))
    row = rollup.build_fund(db, "F6")["pos"][0]
    assert (row["k"], row["sec"], row["c"]) == (CVX_LEI, "energy", "US")  # from the row it joined, not its own filing's GB


def test_listings_hold_every_ticker_with_where_it_is_listed_and_how_many_positions(monkeypatch, db):
    class_a, class_c, german, odd = "US02079K3059", "US02079K1079", "DE000A14Y6F1", "XS0000000099"
    for series in ("F1", "F2", "F3"):
        add_position(db, series=series, lei=GOOG_LEI, name="Alphabet Inc Class A", isin=class_a)
    add_position(db, series="F1", lei=GOOG_LEI, name="Alphabet Inc Class C", isin=class_c)
    add_position(db, series="F4", lei=None, name="Alphabet Inc Class C", isin=class_c)     # no LEI: its FIGI's
    add_position(db, series="F5", lei=GOOG_LEI, name="Alphabet Inc", isin=german)
    add_position(db, series="F6", lei=GOOG_LEI, name="Alphabet Inc", isin=odd)
    add_idmap(db, class_a, "GOOGL", "ALPHABET INC-CL A", exch="US", figi="BBG009S39JX6")
    add_idmap(db, class_c, "GOOG", "ALPHABET INC-CL C", exch="US", figi="BBG009S3NB30")
    add_idmap(db, german, "ABEA", "ALPHABET INC-CL A", exch="GR", figi="BBG000BBZZZ1")
    add_idmap(db, odd, "ABC9", "ALPHABET INC", exch="Q9", figi="BBG000BBZZZ2")              # an exchange code not in the map
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    assert build_securities(db) == 1
    assert field(db, GOOG_LEI, "ticker") == "GOOGL"
    assert listings(db) == [(GOOG_LEI, "ABC9", None, 1), (GOOG_LEI, "ABEA", "DE", 1), (GOOG_LEI, "GOOG", "US", 2),
                            (GOOG_LEI, "GOOGL", "US", 3)]


def test_listings_are_rebuilt_each_time(monkeypatch, db):
    for series in ("F1", "F2"):
        add_position(db, series=series, lei=GOOG_LEI, name="Alphabet Inc Class A", isin="US02079K3059")
    add_idmap(db, "US02079K3059", "GOOGL", "ALPHABET INC-CL A", figi="BBG009S39JX6")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    build_securities(db)
    assert listings(db) == [(GOOG_LEI, "GOOGL", "US", 2)]
    db.execute("DELETE FROM positions WHERE series_key = 'F2'")
    build_securities(db)
    assert listings(db) == [(GOOG_LEI, "GOOGL", "US", 1)]


def test_a_listing_counts_registrants_not_series(monkeypatch, db):
    for i in range(40):                                                    # one registrant's 40 series
        db.execute("INSERT INTO funds(series_key, accession) VALUES (?, ?)", (f"FAM{i}", f"acc-FAM{i}"))
        db.execute("INSERT INTO filings(accession, series_key, cik) VALUES (?, ?, ?)",
                   (f"acc-FAM{i}", f"FAM{i}", "0000000042" if i % 2 else "42"))
        add_position(db, series=f"FAM{i}", lei=GOOG_LEI, name="Alphabet Inc Class A", isin="US02079K3059")
    add_position(db, series="OTHER", lei=GOOG_LEI, name="Alphabet Inc Class A", isin="US02079K3059")  # no CIK: itself
    add_idmap(db, "US02079K3059", "GOOGL", "ALPHABET INC-CL A", figi="BBG009S39JX6")
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {})
    build_securities(db)
    assert listings(db) == [(GOOG_LEI, "GOOGL", "US", 2)]


def test_exchanges_file():
    data = load_data("exchanges.json")
    exch = data["exchanges"]
    assert data["_about"]
    assert all(re.fullmatch(r"[A-Z0-9]{2}", k) and re.fullmatch(r"[A-Z]{2}", v) for k, v in exch.items())
    known = set(load_data("regions.json")["regions"]) | {"US"}
    assert set(exch.values()) <= known
    for code, country in {"US": "US", "UN": "US", "UW": "US", "JT": "JP", "JP": "JP", "HK": "HK", "KS": "KR", "TT": "TW",
                          "GY": "DE", "GR": "DE", "SW": "CH", "SE": "CH", "NO": "NO", "LN": "GB", "FP": "FR", "CH": "CN",
                          "CN": "CA", "SS": "SE", "AU": "AU", "IT": "IL", "IM": "IT"}.items():
        assert exch[code] == country, code
    assert classify.listing_country("JT") == "JP" and classify.listing_country(" jt ") == "JP"
    assert classify.listing_country("Q9") is None and classify.listing_country(None) is None


def test_a_bad_country_in_the_exchanges_file_is_refused():
    data = copy.deepcopy(load_data("exchanges.json"))
    data["exchanges"]["JT"] = "Japan"
    with pytest.raises(ValueError):
        classify._check("exchanges.json", data)


# ---- U.S. territories are the United States ----------------------------------------------------

TERRITORIES = ("PR", "VI", "GU", "AS", "MP")


def test_a_pr_company_from_gleif_is_us_even_when_stored_earlier(db):
    add_security(db, key=MDT_LEI, lei=MDT_LEI)
    set_gleif_country(db, MDT_LEI, "PR")                      # as an earlier run stored it
    assign(db)
    assert (country_of(db, MDT_LEI), region_of(db, MDT_LEI)) == ("US", "north_america")


def test_territories_from_a_filings_country_are_us_and_count_with_it(db):
    add_security(db, key=MDT_LEI, lei=MDT_LEI)
    for c in ("PR", "VI", "US", "CA", "CA"):                  # three U.S. positions against two Canadian ones
        add_position(db, lei=MDT_LEI, country=c)
    assign(db)
    assert (country_of(db, MDT_LEI), region_of(db, MDT_LEI)) == ("US", "north_america")


def test_territories_are_not_listed_and_never_read_as_canada():
    assert not set(TERRITORIES) & set(classify.regions())
    assert {classify.home_country(c) for c in TERRITORIES} == {"US"}
    assert [classify.home_country(c) for c in ("US", "CA", "GL", None)] == ["US", "CA", "GL", None]
    assert [region_for(c) for c in TERRITORIES] == ["north_america"] * 5


def test_greenland_is_in_developed_europe():
    assert region_for("GL") == "europe_developed"
