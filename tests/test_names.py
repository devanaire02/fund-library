import json

import pytest

from pipeline import names
from pipeline.publish import write_site


def shown(filed, **kw):
    return names.publish(filed, **kw)[0]


# (what the filing says, CIK, ticker, how it should read)
TABLE = [
    # all caps, brand missing
    ("GROWTH FUND OF AMERICA — Class A", 44201, "AGTHX", "American Funds Growth Fund of America — Class A"),
    ("TAX EXEMPT BOND FUND OF AMERICA — Class A", 50142, "AFTEX", "American Funds Tax-Exempt Bond Fund of America — Class A"),
    ("INVESTMENT CO OF AMERICA — Class A", 51931, "AIVSX", "American Funds Investment Company of America — Class A"),
    ("EUPAC FUND — Class A", 719603, "AEPGX", "American Funds EUPAC Fund — Class A"),
    ("CAPITAL INCOME BUILDER — Class A", 811968, "CAIBX", "American Funds Capital Income Builder — Class A"),
    ("AMERICAN FUNDS FUNDAMENTAL INVESTORS — Class A", 39473, "ANCFX", "American Funds Fundamental Investors — Class A"),
    ("AMCAP FUND — Class A", 4405, "AMCPX", "American Funds AMCAP Fund — Class A"),
    ("VANGUARD WELLINGTON FUND — Investor Shares", 105544, "VWELX", "Vanguard Wellington Fund — Investor Shares"),
    # class repeats the series
    ("iShares Core S&P 500 ETF — iShares Core S&P 500 ETF", None, "IVV", "iShares Core S&P 500 ETF"),
    ("Fidelity 500 Index Fund — Fidelity 500 Index Fund", None, "FXAIX", "Fidelity 500 Index Fund"),
    ("T. Rowe Price Growth Stock Fund, Inc. — T. Rowe Price Growth Stock Fund, Inc.", None, "PRGFX", "T. Rowe Price Growth Stock Fund"),
    ("Alger Capital Appreciation Fund — Alger Capital Appreciation Fund Class A", None, "ACAAX", "Alger Capital Appreciation Fund — Class A"),
    ("Schwab S&P 500 Index Fund — Schwab S&P 500 Index Fund", None, "SWPPX", "Schwab S&P 500 Index Fund"),
    # marks and suffixes
    ("Invesco QQQ Trust, Series 1", None, "QQQ", "Invesco QQQ Trust"),
    ("YieldMax(R) MSTR Option Income Strategy ETF — YieldMax(R) MSTR Option Income Strategy ETF", None, "MSTY",
     "YieldMax MSTR Option Income Strategy ETF"),
    ("ROBO Global® Artificial Intelligence ETF", None, "THNQ", "ROBO Global Artificial Intelligence ETF"),
    ("Some Fund(TM) — Class A", None, "X", "Some Fund — Class A"),
    ("NEUBERGER MUNICIPAL FUND INC.", None, "NBH", "Neuberger Municipal Fund"),
    ("Federated Hermes Municipal Bond Fund, Inc. — Class F Shares", None, "LMFFX", "Federated Hermes Municipal Bond Fund — Class F Shares"),
    # Vanguard ETF share class
    ("Vanguard Total Stock Market Index Fund — ETF Shares", None, "VTI", "Vanguard Total Stock Market ETF"),
    ("Vanguard Total Bond Market Index Fund — ETF Shares", None, "BND", "Vanguard Total Bond Market ETF"),
    ("Vanguard Total International Stock Index Fund — ETF Shares", None, "VXUS", "Vanguard Total International Stock ETF"),
    ("Vanguard Dividend Appreciation Index Fund — ETF Shares", None, "VIG", "Vanguard Dividend Appreciation ETF"),
    ("Vanguard Real Estate Index Fund — ETF Shares", None, "VNQ", "Vanguard Real Estate ETF"),
    ("Vanguard Wellington Fund — ETF Shares", None, "X", "Vanguard Wellington ETF"),
    # a street name beats the rules
    ("Vanguard 500 Index Fund — ETF Shares", None, "VOO", "Vanguard S&P 500 ETF"),
    ("SPDR Gold Trust", None, "GLD", "SPDR Gold Shares"),
    # fine already: untouched
    ("Vanguard 500 Index Fund — Admiral Shares", None, "VFIAX", "Vanguard 500 Index Fund — Admiral Shares"),
    ("PIMCO Income Fund — Institutional", None, "PIMIX", "PIMCO Income Fund — Institutional"),
    ("Dodge & Cox Stock Fund — Class I", None, "DODGX", "Dodge & Cox Stock Fund — Class I"),
    ("SPDR S&P 500 ETF Trust", None, "SPY", "SPDR S&P 500 ETF Trust"),
    ("Grayscale Bitcoin Trust ETF", None, "GBTC", "Grayscale Bitcoin Trust ETF"),
    ("Invesco Discovery Fund Class A", None, "OPOCX", "Invesco Discovery Fund Class A"),
    # a mixed-case name is never title-cased, even with an odd word in it
    ("ProShares Ultra SK hynix — ProShares Ultra SK hynix", None, "SKHU", "ProShares Ultra SK hynix"),
    ("Hotchkis & Wiley Large Cap Fundamental Value Fund — Class I", None, "HWLIX", "Hotchkis & Wiley Large Cap Fundamental Value Fund — Class I"),
    # all caps, no brand: title case, nothing added
    ("DFA TWO-YEAR FIXED INCOME PORTFOLIO — DFA TWO-YEAR FIXED INCOME PORTFOLIO", None, "DFCFX", "DFA Two-Year Fixed Income Portfolio"),
    ("FRANKLIN OHIO TAX-FREE INCOME FUND — CLASS C", None, "FOITX", "Franklin Ohio Tax-Free Income Fund — Class C"),
    ("INVESCO EQUITY AND INCOME FUND — CLASS R", None, "ACESX", "Invesco Equity and Income Fund — Class R"),
    ("THE GABELLI GROWTH FUND — CLASS AAA", None, "GABGX", "The Gabelli Growth Fund — Class AAA"),
    ("CALIFORNIA INTERMEDIATE TERM TAX FREE BOND FUND — I CLASS", None, "BCTIX", "California Intermediate-Term Tax-Free Bond Fund — I Class"),
    ("BLACKROCK MUNIHOLDINGS FUND, INC.", None, "MHD", "BlackRock Muniholdings Fund"),
    ("ALLIANCEBERNSTEIN NATIONAL MUNICIPAL INCOME FUND", None, "AFB", "AllianceBernstein National Municipal Income Fund"),
    ("SAAT DEFENSIVE STRATEGY FUND — SAAT DEFENSIVE STRATEGY FUND - CLASS D", None, "SDSDX", "SAAT Defensive Strategy Fund — Class D"),
    ("U.S. GOVERNMENT SELECT MONEY MARKET FUND — U.S. GOVERNMENT SELECT MONEY MARKET FUND", None, "NOSXX",
     "U.S. Government Select Money Market Fund"),
    ("NORTHERN TRUST US EQUITY ETF — NORTHERN TRUST US EQUITY ETF", None, "NOEQ", "Northern Trust US Equity ETF"),
    ("FRANKLIN SMALL CAP GROWTH FUND — CLASS C", None, "FCSGX", "Franklin Small Cap Growth Fund — Class C"),
    # ampersands, digits, hyphens and slashes
    ("CAPITAL WORLD GROWTH & INCOME FUND — CLASS A", None, "CWGIX", "Capital World Growth & Income Fund — Class A"),
    ("S&P 500 INDEX FUND — INSTITUTIONAL CLASS", None, "X", "S&P 500 Index Fund — Institutional Class"),
    ("TARGET RETIREMENT 2050 FUND — R6 CLASS", None, "X", "Target Retirement 2050 Fund — R6 Class"),
    ("CORE 30/70 CONSERVATIVE ALLOCATION ETF", None, "AOK", "Core 30/70 Conservative Allocation ETF"),
    ("MID-CAP VALUE/GROWTH FUND — CLASS Z-2", None, "X", "Mid-Cap Value/Growth Fund — Class Z-2"),
    ("FUND FOR A BETTER WORLD", None, "X", "Fund for a Better World"),
    ("THE FUND OF THE WORLD", None, "X", "The Fund of the World"),
    ("TIPS ESG REIT AI ETF", None, "X", "TIPS ESG REIT AI ETF"),
    ("ONE CHOICE PORTFOLIO: CONSERVATIVE — R CLASS", None, "AORSX", "One Choice Portfolio: Conservative — R Class"),
    ("ARTISAN GLOBAL VALUE FUND II — INVESTOR CLASS", None, "X", "Artisan Global Value Fund II — Investor Class"),
]


@pytest.mark.parametrize("filed,cik,ticker,want", TABLE)
def test_name_table(filed, cik, ticker, want):
    assert shown(filed, cik=cik, ticker=ticker) == want


def test_fund_is_not_an_acronym():
    assert shown("GROWTH FUND") == "Growth Fund"
    assert shown("BOND TRUST — CLASS A") == "Bond Trust — Class A"
    assert shown("MGMT FUND LTD") == "Mgmt Fund Ltd"


def test_nf_is_the_filed_name_and_only_where_it_differs():
    n, nf = names.publish("GROWTH FUND OF AMERICA — Class A", cik="0000044201")
    assert n == "American Funds Growth Fund of America — Class A" and nf == "GROWTH FUND OF AMERICA — Class A"
    assert names.publish("PIMCO Income Fund — Institutional") == ("PIMCO Income Fund — Institutional", None)
    assert names.publish("Invesco QQQ Trust, Series 1") == ("Invesco QQQ Trust", "Invesco QQQ Trust, Series 1")
    assert names.publish(None) == (None, None) and names.publish("  ") == (None, None)


def test_brand_needs_the_registrant_not_just_the_name():
    assert shown("GROWTH FUND OF AMERICA — Class A") == "Growth Fund of America — Class A"                 # some other filer
    assert shown("GROWTH FUND OF AMERICA — Class A", cik=999999) == "Growth Fund of America — Class A"
    assert shown("GROWTH FUND OF AMERICA — Class A", cik="44201") == "American Funds Growth Fund of America — Class A"
    assert shown("GROWTH FUND OF AMERICA — Class A", cik="0000044201") == "American Funds Growth Fund of America — Class A"


def test_brand_on_a_series_name_alone():
    assert shown("INVESTMENT CO OF AMERICA", cik=51931) == "American Funds Investment Company of America"


def test_street_name_by_class_id_or_ticker():
    cfg = {"street": {"C000123": "By Class", "ABCD": "By Ticker"}, "brands": {}}
    assert names.publish("Raw — Raw", class_id="C000123", ticker="ABCD", cfg=cfg)[0] == "By Class"
    assert names.publish("Raw — Raw", ticker="abcd", cfg=cfg)[0] == "By Ticker"
    assert names.publish("Raw — Raw", ticker="ZZZZ", cfg=cfg)[0] == "Raw"


def test_a_class_that_adds_nothing_is_dropped():
    assert shown("Some Fund — Shares") == "Some Fund"
    assert shown("Some ETF — ETF Shares") == "Some ETF"
    assert shown("Some Fund — Class A") == "Some Fund — Class A"


def test_data_file_entries_carry_their_source():
    raw = json.loads(names.DATA.read_text(encoding="utf-8"))
    assert raw["street"] and all(e["name"] and e["src"].startswith("https://") and e["checked"] for e in raw["street"].values())
    regs = raw["brands"]["american_funds"]["registrants"]
    assert len(regs) >= 20
    for cik, e in regs.items():
        assert cik.isdigit() and not cik.startswith("0")                  # no leading zeros, as the tickers table keeps it
        assert e["name"] and not e["name"].startswith("American Funds")      # the prefix is added in code, once
        assert e["src"].startswith("https://") and cik.zfill(10) in e["src"]
    cfg = names.load(names.DATA)
    assert set(cfg["brands"]) == set(regs)


# --- published files ---

def test_tickers_json_carries_n_and_nf(built_db, tmp_path):
    built_db.execute("INSERT OR REPLACE INTO tickers(ticker, series_key, class_id, cik, kind, name) VALUES "
                     "('AGTHX','S000009228','C000025064','44201','mf','GROWTH FUND OF AMERICA — Class A')")
    built_db.execute("INSERT OR REPLACE INTO tickers(ticker, series_key, class_id, cik, kind, name) VALUES "
                     "('VOO','S000002839','C000092055','102909','etf','Vanguard 500 Index Fund — ETF Shares')")
    built_db.execute("INSERT OR REPLACE INTO tickers(ticker, series_key, class_id, cik, kind, name) VALUES "
                     "('DODGX','S000011202','C000030875','29440','mf','Dodge & Cox Stock Fund — Class I')")
    write_site(built_db, tmp_path, sources={})
    tk = json.loads((tmp_path / "tickers.json").read_text())
    assert tk["AGTHX"]["n"] == "American Funds Growth Fund of America — Class A"
    assert tk["AGTHX"]["nf"] == "GROWTH FUND OF AMERICA — Class A"
    assert tk["VOO"]["n"] == "Vanguard S&P 500 ETF" and tk["VOO"]["nf"] == "Vanguard 500 Index Fund — ETF Shares"
    assert tk["DODGX"]["n"] == "Dodge & Cox Stock Fund — Class I" and "nf" not in tk["DODGX"]     # same: no nf


def test_fees_json_gains_no_name_field(built_db, tmp_path):
    write_site(built_db, tmp_path, sources={})
    fees = json.loads((tmp_path / "fees.json").read_text())
    assert all("nf" not in v and set(v) <= {"g", "n", "wv", "we", "b1", "af", "fl", "dl", "to", "x10", "ib", "d", "url", "src"}
               for v in fees.values())                          # fees `n` is the net ratio; names live in tickers.json


def test_h_doc_names(built_db, tmp_path):
    built_db.execute("UPDATE funds SET name = 'GROWTH FUND OF AMERICA' WHERE series_key = 'S000012762'")
    built_db.execute("UPDATE tickers SET cik = '44201' WHERE series_key = 'S000012762'")   # the registrant the series files under
    write_site(built_db, tmp_path, sources={})
    doc = json.loads((tmp_path / "h" / "S000012762.json").read_text())
    assert doc["n"] == "American Funds Growth Fund of America" and doc["nf"] == "GROWTH FUND OF AMERICA"


def test_h_doc_without_a_change_has_no_nf(built_db, tmp_path):
    built_db.execute("UPDATE funds SET name = 'Fine Fund' WHERE series_key = 'S000012762'")
    write_site(built_db, tmp_path, sources={})
    doc = json.loads((tmp_path / "h" / "S000012762.json").read_text())
    assert doc["n"] == "Fine Fund" and "nf" not in doc
