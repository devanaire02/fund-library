import json
import math

import pytest

from pipeline import publish, rollup, taxdata
from pipeline.publish import file_name, write_site
from tests.conftest import CLASS_WITHOUT_FEES
from tests.helpers import load_data


def test_file_name():
    assert file_name("C:884394") == "h/C_884394.json" and file_name("S000012762") == "h/S000012762.json"


def test_site_never_carries_cusip_or_isin(built_db, tmp_path):
    write_site(built_db, tmp_path, sources={})
    ids = {r[0] for r in built_db.execute("select cusip from positions union select isin from positions") if r[0]}
    assert ids                                               # the fixtures do carry identifiers
    for f in tmp_path.rglob("*.json"):
        text = f.read_text()
        assert '"cusip"' not in text and '"isin"' not in text
        assert not any(i in text for i in ids), f


def test_regions_file_is_published(built_db, tmp_path):
    write_site(built_db, tmp_path, sources={})
    got = json.loads((tmp_path / "regions.json").read_text())
    assert got["US"] == "north_america" and got["KR"] == "asia_developed" and got["IL"] == "africa_middle_east"
    assert got == load_data("regions.json")["regions"]
    assert "regions.json" in (tmp_path / "index.html").read_text()


def test_unknown_fee_is_absent_not_zero(built_db, tmp_path):
    write_site(built_db, tmp_path, sources={})
    fees = json.loads((tmp_path / "fees.json").read_text())
    assert CLASS_WITHOUT_FEES not in fees
    assert fees and all(v["g"] != 0 or v["g"] is None for v in fees.values())


def test_manifest_shape(built_db, tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_RUN_NUMBER", raising=False)
    m = write_site(built_db, tmp_path, sources={"sec_nport": {"ok": True}})
    assert m["schema"] == 1 and set(m) >= {"version", "built", "sources", "counts"}
    assert json.loads((tmp_path / "manifest.json").read_text()) == m
    assert m["sources"]["sec_nport"] == {"ok": True}
    assert m["sources"]["tickerinside"]["attribution"] == "Some ETF holdings: TickerInside (tickerinside.com), CC BY 4.0"
    assert set(m["counts"]) == {"tickers", "funds", "fees", "securities", "stocks", "dropped"} and m["counts"]["dropped"] == 0
    assert m["built"].endswith("Z") and m["version"].endswith(".0")


def test_version_uses_run_number(built_db, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "17")
    assert write_site(built_db, tmp_path, sources={})["version"].endswith(".17")


def test_files_match_the_schema(built_db, tmp_path):
    write_site(built_db, tmp_path, sources={})
    tk = json.loads((tmp_path / "tickers.json").read_text())
    assert tk["VTI"]["k"] == "etf" and tk["VTI"]["s"] == "S000002848" and tk["VTI"]["n"]
    assert tk["GLD"]["asset"] == "gold" and "asset" not in tk["VTI"]
    fees = json.loads((tmp_path / "fees.json").read_text())
    assert set(next(iter(fees.values()))) == {"g", "n", "wv", "we", "b1", "af", "fl", "dl", "to", "x10", "ib", "d", "url", "src"}
    assert (tmp_path / "h" / "S000012762.json").exists()
    doc = json.loads((tmp_path / "h" / "S000012762.json").read_text())
    assert doc["s"] == "S000012762" and "pos" in doc
    tax = json.loads((tmp_path / "tax.json").read_text())
    assert any("tcr" in v for v in tax.values())
    html = (tmp_path / "index.html").read_text()
    assert html.count("<p>") == 1 and "TickerInside" in html and "Fidelity" not in html


def test_site_is_rebuilt_from_empty(built_db, tmp_path):
    (tmp_path / "h").mkdir()
    (tmp_path / "h" / "OLD.json").write_text("{}")
    write_site(built_db, tmp_path, sources={})
    assert not (tmp_path / "h" / "OLD.json").exists()


def _with_extra(monkeypatch, docs):
    real = rollup.all_funds

    def gen(conn, today=None, **kw):
        yield from real(conn, today, **kw)
        yield from docs
    monkeypatch.setattr(publish.rollup, "all_funds", gen)


def test_h_doc_with_identifier_in_a_name_is_dropped_and_counted(built_db, tmp_path, monkeypatch):
    cusip = built_db.execute("select cusip from positions where length(cusip) = 9 limit 1").fetchone()[0]
    bad = {"s": "S999999999", "n": f"Fund {cusip.lower()} shares", "pos": [], "x": {}}
    leak_isin = {"s": "S999999998", "n": "Fine", "pos": [{"k": "k", "n": "A" + cusip + "Z"}]}
    ok = {"s": "S999999997", "n": "Fine fund", "pos": [], "url": f"https://example.com/{cusip}"}   # a url is exempt
    _with_extra(monkeypatch, [("S999999999", bad), ("S999999998", leak_isin), ("S999999997", ok)])
    m = write_site(built_db, tmp_path, sources={})
    assert m["counts"]["dropped"] == 2
    assert not (tmp_path / "h" / "S999999999.json").exists() and not (tmp_path / "h" / "S999999998.json").exists()
    assert (tmp_path / "h" / "S999999997.json").exists() and (tmp_path / "h" / "S000012762.json").exists()
    assert m["counts"]["funds"] == len(list((tmp_path / "h").glob("*.json")))


def test_cusip_inside_a_us_isin_is_banned(built_db, tmp_path, monkeypatch):
    built_db.execute("UPDATE positions SET isin = 'US0378331005' WHERE series_key = 'S000012762' AND n = 1")
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "x 037833100 y", "pos": []})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 1


def test_nan_in_an_h_doc_drops_it(built_db, tmp_path, monkeypatch):
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "na": float("nan")})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 1


def test_isin_key_in_a_global_file_raises(built_db, tmp_path, monkeypatch):
    monkeypatch.setattr(taxdata, "doc", lambda conn: {"C1": {"isin": "x"}})
    with pytest.raises(ValueError):
        write_site(built_db, tmp_path, sources={})


def test_cusip_key_nested_in_an_h_doc_drops_it(built_db, tmp_path, monkeypatch):
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "pos": [{"cusip": "x"}]})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 1


@pytest.mark.parametrize("bad", [float("nan"), math.inf, -math.inf])
def test_non_finite_number_in_a_global_file_raises(built_db, tmp_path, monkeypatch, bad):
    monkeypatch.setattr(taxdata, "doc", lambda conn: {"C1": {"yld": bad}})
    with pytest.raises(ValueError):
        write_site(built_db, tmp_path, sources={})


def test_identifier_in_a_ticker_name_raises(built_db, tmp_path):
    cusip = built_db.execute("select cusip from positions where length(cusip) = 9 limit 1").fetchone()[0]
    built_db.execute("UPDATE tickers SET name = ? WHERE ticker = 'VTI'", (f"Total {cusip} Fund",))
    with pytest.raises(ValueError):
        write_site(built_db, tmp_path, sources={})


def test_own_ids_are_compared_whole_not_scanned(built_db, tmp_path, monkeypatch):
    cls = "C000007807"
    built_db.execute("INSERT OR REPLACE INTO tickers(ticker, series_key, class_id, kind, name) VALUES ('ZZZ','S000007807',?, 'mf','Zed')", (cls,))
    built_db.execute("INSERT INTO positions(series_key, n, name, cusip) VALUES ('S000012762', 99, 'Odd', '000007807')")
    _with_extra(monkeypatch, [("S000007807", {"s": "S000007807", "n": "Zed", "pos": [{"k": "BBG000B9XRY4", "t": "ZZZ"}],
                                              "fof": [{"s": "S000007807", "w": 0.1}]})])
    m = write_site(built_db, tmp_path, sources={})
    assert json.loads((tmp_path / "tickers.json").read_text())["ZZZ"]["c"] == cls
    assert (tmp_path / "h" / "S000007807.json").exists() and m["counts"]["dropped"] == 0


def test_a_name_holding_the_cusip_is_still_caught(built_db, tmp_path, monkeypatch):
    built_db.execute("INSERT INTO positions(series_key, n, name, cusip) VALUES ('S000012762', 99, 'Odd', '000007807')")
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "Fund 000007807 B", "pos": []}),
                              ("S999999998", {"s": "S999999998", "n": "000007807", "pos": []})])   # equal as a whole value
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 2


APPLE_LEI = "HWUPKR0MPOU8FGXBT394"


def _ban(db, *cusips):
    for c in cusips:
        n = db.execute("SELECT MAX(n) + 1 FROM positions WHERE series_key = 'S000012762'").fetchone()[0]
        db.execute("INSERT INTO positions(series_key, n, name, cusip) VALUES ('S000012762', ?, 'Odd', ?)", (n, c))


@pytest.mark.parametrize("text", ["U:037833100:5", "X:037833100", "C:037833100", "037833100", "AB037833100XYZ12345",
                                  "HWUPKR0MPOU8FGXBT395"])     # the last two: 20 characters but not a valid LEI
def test_look_alike_ids_are_still_scanned(built_db, tmp_path, monkeypatch, text):
    _ban(built_db, "037833100", "OU8FGXBT3")
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "x", "pos": [{"k": text}]})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 1


@pytest.mark.parametrize("text", [APPLE_LEI, "C000007807", "S000007807", "BBG000B9XRY2", "C:884394", "X:SPY", "U:S000007807:12"])
def test_real_id_shapes_publish_even_when_a_window_is_banned(built_db, tmp_path, monkeypatch, text):
    windows = [text[i:i + 9] for i in range(len(text) - 8) if publish._cusip_ok(text[i:i + 9])]
    assert windows or len(text) < 9, text         # the case only means something if a window is a real CUSIP
    _ban(built_db, *windows)
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "x", "pos": [{"k": text}]})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 0


# ---- only real identifiers are banned (final review) ----

def test_check_digits():
    assert publish._cusip_ok("037833100") and publish._cusip_ok("000007807") and publish._cusip_ok("OU8FGXBT3")
    assert not publish._cusip_ok("037833101") and not publish._cusip_ok("DEVELOPED") and not publish._cusip_ok("03783310")
    assert publish._isin_ok("US0378331005") and publish._isin_ok("JP3633400001") and publish._isin_ok("US02079K3059")
    assert not publish._isin_ok("US0378331006") and not publish._isin_ok("ABCDEFGHIJKL") and not publish._isin_ok("US037833100")


def test_a_junk_word_in_an_identifier_column_does_not_drop_a_fund_that_contains_it(built_db, tmp_path, monkeypatch):
    _ban(built_db, "DEVELOPED")                                                 # nine letters, not a CUSIP
    built_db.execute("INSERT INTO positions(series_key, n, name, isin) VALUES ('S000012762', 98, 'Odd', 'INTERNATION')")  # 12 letters
    built_db.execute("INSERT INTO positions(series_key, n, name, isin) VALUES ('S000012762', 99, 'Odd', 'ABCDEFGHIJKL')")
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "Developed markets ABCDEFGHIJKL fund", "pos": []})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 0


def test_a_twelve_character_value_that_fails_the_isin_check_is_not_banned(built_db, tmp_path, monkeypatch):
    built_db.execute("INSERT INTO positions(series_key, n, name, isin) VALUES ('S000012762', 99, 'Odd', 'US0378331006')")   # bad check digit
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "x US0378331006 y", "pos": []})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 0


def test_a_real_cusip_and_a_real_isin_are_still_caught(built_db, tmp_path, monkeypatch):
    _ban(built_db, "DEVELOPED", "037833100")
    built_db.execute("INSERT INTO positions(series_key, n, name, isin) VALUES ('S000012762', 99, 'Odd', 'JP3633400001')")
    _with_extra(monkeypatch, [("S999999999", {"s": "S999999999", "n": "Fund 037833100", "pos": []}),
                              ("S999999998", {"s": "S999999998", "n": "Fund jp3633400001", "pos": []}),
                              ("S999999997", {"s": "S999999997", "n": "Developed markets fund", "pos": []})])
    assert write_site(built_db, tmp_path, sources={})["counts"]["dropped"] == 2


# ---- stocks.json: an individual stock's ticker to the company key it carries in the funds' h/ documents ----

ALPHABET, APPLE, MICROSOFT = "5493006MHB84DD0ZWV18", "HWUPKR0MPOU8FGXBT394", "INR2EJN1ERAN0W5ZP974"


def _company(db, key, name, tickers, sector="technology", country="US", size=None, style=None):
    """A company in `securities`, with its listings: (ticker, market country or None, registrants)."""
    db.execute("INSERT INTO securities(key, name, ticker, sector, country, size, style) VALUES (?,?,?,?,?,?,?)",
               (key, name, tickers[0][0] if tickers else None, sector, country, size, style))
    db.executemany("INSERT INTO listings(key, ticker, country, n) VALUES (?,?,?,?)", [(key, *t) for t in tickers])


@pytest.fixture
def stocks_site(built_db, tmp_path):
    _company(built_db, ALPHABET, "Alphabet Inc", [("GOOGL", "US", 40), ("GOOG", "US", 35), ("ABEA", "DE", 2)],
             size="L", style="G")
    _company(built_db, APPLE, "Apple Inc", [("AAPL", "US", 90), ("APC", "DE", 3)], size="L", style="G")
    built_db.execute("INSERT INTO tickers(ticker, series_key, class_id, kind, name) VALUES ('VOO', 'S000002839', 'C000007773', 'etf', 'A fund')")
    _company(built_db, "N:A FUND SHARES", "A fund", [("VOO", "US", 5), ("VTI", "US", 5)], sector=None, country=None)
    write_site(built_db, tmp_path, sources={})
    return tmp_path


def _stocks(site):
    return json.loads((site / "stocks.json").read_text())


def test_stocks_lists_us_tickers_with_their_company_key(stocks_site):
    s = _stocks(stocks_site)
    assert s["GOOG"]["k"] == s["GOOGL"]["k"] == ALPHABET        # both of Alphabet's share classes carry Alphabet's key
    assert s["AAPL"] == {"k": APPLE, "n": "Apple Inc", "c": "US", "sec": "technology", "sz": "L", "ss": "LG"}


def test_stocks_leaves_out_fund_tickers(stocks_site):
    s = _stocks(stocks_site)
    assert "VOO" not in s and "VTI" not in s                    # in tickers.json, so a fund and not a stock


def test_stocks_leaves_out_foreign_lines_and_suffixed_tickers(built_db, tmp_path):
    _company(built_db, ALPHABET, "Alphabet Inc", [("GOOGL", "US", 40), ("ABEA", "DE", 2), ("ABC9", None, 1)])
    _company(built_db, MICROSOFT, "Microsoft Corp", [("MSFT", "US", 80), ("MSF.DE", "US", 1), ("MSFT.US", "US", 1)])
    write_site(built_db, tmp_path, sources={})
    s = json.loads((tmp_path / "stocks.json").read_text())
    assert set(s) == {"GOOGL", "MSFT"}        # a German line, a line whose market is unknown and CODE.XX lines are out


def test_stocks_normalizes_a_class_share_ticker_like_the_fund_files(built_db, tmp_path):
    _company(built_db, "N:BERKSHIRE", "Berkshire Hathaway Inc", [("BRK/B", "US", 30), ("BF B", "US", 4)])
    write_site(built_db, tmp_path, sources={})
    s = json.loads((tmp_path / "stocks.json").read_text())
    assert s["BRK.B"]["k"] == "N:BERKSHIRE" and s["BF.B"]["k"] == "N:BERKSHIRE" and "BRK/B" not in s


def test_stocks_never_writes_unknown_as_zero(built_db, tmp_path):
    _company(built_db, "N:BARE", "Bare Co", [("BARE", "US", 3)], sector=None, country=None)
    _company(built_db, "N:HALF", "Half Co", [("HALF", "US", 3)], sector="energy", size="M", style=None)
    built_db.execute("UPDATE securities SET name = NULL WHERE key = 'N:BARE'")
    write_site(built_db, tmp_path, sources={})
    s = json.loads((tmp_path / "stocks.json").read_text())
    assert s["BARE"] == {"k": "N:BARE"}                         # no name, country, sector, size or style: all left out
    assert s["HALF"] == {"k": "N:HALF", "n": "Half Co", "c": "US", "sec": "energy", "sz": "M"}   # no style: no "ss"
    assert all(v not in (0, None) for e in s.values() for v in e.values())


def test_stocks_leaves_out_a_sector_the_site_does_not_know(built_db, tmp_path):
    _company(built_db, "N:ODD", "Odd Co", [("ODD", "US", 3)], sector="mystery")
    write_site(built_db, tmp_path, sources={})
    assert "sec" not in json.loads((tmp_path / "stocks.json").read_text())["ODD"]


def test_stocks_takes_the_key_the_fund_files_would(built_db, tmp_path):
    _company(built_db, "N:BIG", "Big Co", [("TWIN", "US", 8)])
    _company(built_db, "N:SMALL", "Small Co", [("TWIN", "US", 1)])      # 8 of 9 registrants: past two thirds
    _company(built_db, "N:EVEN1", "Even One", [("SPLIT", "US", 5)])
    _company(built_db, "N:EVEN2", "Even Two", [("SPLIT", "US", 5)])     # no majority: the page cannot tell, so it is absent
    write_site(built_db, tmp_path, sources={})
    s = json.loads((tmp_path / "stocks.json").read_text())
    assert s["TWIN"]["k"] == "N:BIG" and "SPLIT" not in s
    assert s["TWIN"]["k"] == rollup.Tickers(built_db).plain("TWIN")[0][0]


def test_stocks_counted_in_the_manifest(stocks_site):
    m = json.loads((stocks_site / "manifest.json").read_text())
    assert m["counts"]["stocks"] == len(_stocks(stocks_site)) == 3


def test_stocks_pass_the_identifier_guard(built_db, tmp_path):
    cusip = built_db.execute("select cusip from positions where length(cusip) = 9 limit 1").fetchone()[0]
    _company(built_db, "N:LEAKY", f"Leaky {cusip} Corp", [("LEAK", "US", 3)])
    write_site(built_db, tmp_path, sources={})                  # the CUSIP is scrubbed from the name, as in an h/ file
    text = (tmp_path / "stocks.json").read_text()
    assert cusip not in text and '"LEAK"' in text and "Leaky" in text


def test_a_cusip_key_or_a_non_finite_number_in_stocks_stops_the_build(built_db, tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "_stocks", lambda conn, banned: {"AAA": {"k": "N:A", "cusip": "x"}})
    with pytest.raises(ValueError, match="stocks.json"):
        write_site(built_db, tmp_path, sources={})
    monkeypatch.setattr(publish, "_stocks", lambda conn, banned: {"AAA": {"k": "N:A", "n": float("nan")}})
    with pytest.raises(ValueError, match="stocks.json"):
        write_site(built_db, tmp_path, sources={})


def test_a_stock_whose_key_is_an_identifier_is_left_out(built_db, tmp_path):
    cusip = built_db.execute("select cusip from positions where length(cusip) = 9 limit 1").fetchone()[0]
    _company(built_db, f"U:{cusip}", "Unkeyed Co", [("UNK", "US", 3)])
    write_site(built_db, tmp_path, sources={})
    s = json.loads((tmp_path / "stocks.json").read_text())
    assert "UNK" not in s and cusip not in (tmp_path / "stocks.json").read_text()


def test_a_closed_end_fund_publishes_its_holdings_under_its_filer_key(built_db, tmp_path):
    from pipeline import store, tickers
    fund = {"series_key": "C:1510599", "name": "PIMCO Dynamic Income Fund", "net_assets": 1e9, "report_date": "2026-09-30",
            "filed": "2026-11-25", "form": "NPORT-P", "accession": "0001-26-000001", "url": "https://www.sec.gov/Archives/edgar/data/1510599/"}
    pos = [{"n": i, "name": f"Bond {i}", "pct": 0.1, "value_usd": 1e8, "asset_cat": "DBT", "issuer_cat": "CORP", "country": "US"} for i in (1, 2, 3)]
    assert store.replace_fund(built_db, fund, pos)
    row = tickers.closed_end({"fields": ["cik", "name", "ticker", "exchange"], "data": [[1510599, "PIMCO Dynamic Income Fund", "PDI", "NYSE"]]},
                             tickers.nport_filers(built_db), {})["PDI"]
    built_db.execute("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, name, asset, src) VALUES (?,?,?,?,?,?,?,?)",
                     ("PDI", row["series_key"], row["class_id"], row["cik"], row["kind"], row["name"], row["asset"], row["src"]))
    publish.write_site(built_db, tmp_path / "site", {})
    tk = json.loads((tmp_path / "site/tickers.json").read_text())
    assert tk["PDI"] == {"s": "C:1510599", "c": "X:PDI", "k": "cef", "n": "PIMCO Dynamic Income Fund"}
    doc = json.loads((tmp_path / "site" / publish.file_name("C:1510599")).read_text())
    assert publish.file_name("C:1510599") == "h/C_1510599.json" and doc["pos"]
    assert "PDI" not in json.loads((tmp_path / "site/fees.json").read_text()) and "X:PDI" not in json.loads((tmp_path / "site/fees.json").read_text())


def test_stocks_publishes_a_us_territory_as_us(built_db, tmp_path):
    _company(built_db, "N:POPULAR", "Popular Inc", [("BPOP", "US", 9)], country="PR")
    write_site(built_db, tmp_path, sources={})
    assert _stocks(tmp_path)["BPOP"]["c"] == "US"
