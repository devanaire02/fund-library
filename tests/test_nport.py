import pytest

from pipeline.nport import bond_metrics, parse_filing, series_key
from tests.helpers import ROOT

FIX = ROOT / "tests" / "fixtures"
NS = "http://www.sec.gov/edgar/nport"


def read(path):
    return path.read_bytes()


def minimal_nport(pct_vals=("1.0",), series_name="Test Fund", series_id="S000000001", sec_extra="", rep_pd="2026-06-30"):
    secs = "".join(
        f"<invstOrSec><name>Holding {i}</name><pctVal>{v}</pctVal>{sec_extra}</invstOrSec>"
        for i, v in enumerate(pct_vals, 1)
    )
    return (
        f'<?xml version="1.0"?><edgarSubmission xmlns="{NS}"><headerData><filerInfo><seriesClassInfo>'
        f"<seriesId>{series_id}</seriesId></seriesClassInfo></filerInfo></headerData><formData><genInfo>"
        f"<regName>Test Trust</regName><seriesName>{series_name}</seriesName><seriesId>{series_id}</seriesId>"
        f"<repPdEnd>2026-12-31</repPdEnd><repPdDate>{rep_pd}</repPdDate></genInfo>"
        f"<fundInfo><netAssets>1000000</netAssets></fundInfo><invstOrSecs>{secs}</invstOrSecs></formData></edgarSubmission>"
    ).encode()


def test_vfifx():
    fund, pos = parse_filing(read(FIX / "nport_vfifx.xml"), "0000932471-26-000001", "752177", "2026-11-24")
    assert fund["series_key"] == "S000012762" and fund["report_date"] == "2026-09-30" and len(pos) == 7
    intl = next(p for p in pos if "International Stock" in p["name"])
    assert intl["lei"] == "BF5U5YXM0ZHVXS3F8G71" and intl["issuer_cat"] == "RF"
    assert intl["pct"] == pytest.approx(0.3602, abs=1e-4)


def test_fund_fields_and_url():
    fund, pos = parse_filing(read(FIX / "nport_vfifx.xml"), "0000932471-26-000001", "0000752177", "2026-11-24")
    assert fund["name"] == "VANGUARD TARGET RETIREMENT 2050 FUND"
    assert fund["lei"] == "DOYXJE71NP7J4HHYUX53"
    assert fund["net_assets"] == pytest.approx(107710691834.77)
    assert fund["filed"] == "2026-11-24" and fund["form"] == "NPORT-P"
    assert fund["accession"] == "0000932471-26-000001"
    assert fund["url"] == "https://www.sec.gov/Archives/edgar/data/752177/000093247126000001/"
    assert [p["n"] for p in pos] == list(range(1, 8))


def test_report_date_is_repPdDate_not_repPdEnd():
    fund, _ = parse_filing(read(FIX / "nport_bond_sample.xml"), "acc", "36405", "2026-11-25")
    assert fund["report_date"] == "2026-09-30"          # repPdEnd in this filing is 2026-12-31


def test_series_key_for_trust_filers():
    assert series_key("N/A", "0000884394") == "C:884394" and series_key(None, "884394") == "C:884394"
    assert series_key("", "884394") == "C:884394"
    assert series_key("S000012762", "752177") == "S000012762"


def test_trust_filer_name_falls_back_to_reg_name():
    fund, _ = parse_filing(minimal_nport(series_name="N/A", series_id="N/A"), "acc", "884394", "2026-11-01")
    assert fund["series_key"] == "C:884394" and fund["name"] == "Test Trust"


def test_bond_metrics():
    assert bond_metrics(1e9, 6.1e5, 80.0, 20.0) == (pytest.approx(6.1), pytest.approx(0.8))
    assert bond_metrics(1e9, None, None, None) == (None, None)
    assert bond_metrics(0, 6.1e5, 80.0, 20.0)[0] is None
    assert bond_metrics(1e9, 6.1e5, 0.0, 0.0)[1] is None


def test_bond_sample_has_duration():
    fund, _ = parse_filing(read(FIX / "nport_bond_sample.xml"), "acc", "36405", "2026-11-25")
    assert 3 < fund["dur"] < 10 and 0.5 < fund["ig"] <= 1


def test_equity_fund_has_no_duration():
    fund, _ = parse_filing(read(FIX / "nport_vxus_head.xml"), "acc", "736054", "2026-11-25")
    assert fund["dur"] is None and fund["ig"] is None


def test_negative_weight_kept():
    _, pos = parse_filing(minimal_nport(pct_vals=["120.0", "-40.0"]), "acc", "1", "2026-11-01")
    assert [p["pct"] for p in pos] == [pytest.approx(1.2), pytest.approx(-0.4)]


def test_na_identifiers_become_none():
    _, pos = parse_filing(read(FIX / "nport_vfifx.xml"), "acc", "752177", "2026-11-24")
    liquidity = next(p for p in pos if "Liquidity" in p["name"])
    assert liquidity["cusip"] is None
    fut = pos[5]                                    # filed with name, lei and cusip all "N/A"
    assert fut["title"].startswith("S&P500 EMINI") and fut["name"] is None and fut["lei"] is None
    assert fut["ticker"] == "ESZ6"
    assert all(p["lei"] != "N/A" and p["cusip"] != "N/A" for p in pos)
    _, pos2 = parse_filing(minimal_nport(sec_extra="<lei>000000000000000000</lei><cusip>000000000</cusip>"), "acc", "1", "2026-11-01")
    assert pos2[0]["lei"] is None and pos2[0]["cusip"] is None


def test_missing_numbers_are_none_not_zero():
    xml = (
        f'<edgarSubmission xmlns="{NS}"><formData><genInfo><seriesName>F</seriesName><seriesId>S1</seriesId>'
        f"<repPdDate>2026-06-30</repPdDate></genInfo><fundInfo/><invstOrSecs><invstOrSec><name>X</name></invstOrSec>"
        f"</invstOrSecs></formData></edgarSubmission>"
    ).encode()
    fund, pos = parse_filing(xml, "acc", "1", "2026-11-01")
    assert fund["net_assets"] is None
    p = pos[0]
    assert p["pct"] is None and p["value_usd"] is None and p["balance"] is None
    assert p["isin"] is None and p["ticker"] is None and p["title"] is None


def test_isin_ticker_balance_unit():
    _, pos = parse_filing(read(FIX / "nport_bond_sample.xml"), "acc", "36405", "2026-11-25")
    hk = next(p for p in pos if p["name"].startswith("Hong Kong"))
    assert hk["isin"] == "HK0000789823" and hk["unit"] == "PA" and hk["balance"] == pytest.approx(12515000.0)
    assert hk["value_usd"] == pytest.approx(10671714.46)
    sec_extra = '<identifiers><ticker value="VTI"/></identifiers>'
    _, pos2 = parse_filing(minimal_nport(sec_extra=sec_extra), "acc", "1", "2026-11-01")
    assert pos2[0]["ticker"] == "VTI"


def test_conditional_asset_and_issuer_descriptions():
    extra = (
        '<assetConditional desc="Commodity pool units" assetCat="OTHER"/>'
        '<issuerConditional desc="Sovereign wealth" issuerCat="OTHER"/>'
    )
    _, pos = parse_filing(minimal_nport(sec_extra=extra), "acc", "1", "2026-11-01")
    assert pos[0]["asset_cat"] == "Commodity pool units" and pos[0]["issuer_cat"] == "Sovereign wealth"


def test_derivative_category():
    extra = '<derivativeInfo><futrDeriv derivCat="FUT"><counterparties/></futrDeriv></derivativeInfo>'
    _, pos = parse_filing(minimal_nport(sec_extra=extra), "acc", "1", "2026-11-01")
    assert pos[0]["deriv_cat"] == "FUT"
    extra2 = "<derivativeInfo><swapDeriv/></derivativeInfo>"
    _, pos2 = parse_filing(minimal_nport(sec_extra=extra2), "acc", "1", "2026-11-01")
    assert pos2[0]["deriv_cat"] == "swapDeriv"
    _, pos3 = parse_filing(minimal_nport(), "acc", "1", "2026-11-01")
    assert pos3[0]["deriv_cat"] is None


def test_all_zero_isin_is_dropped_like_the_bulk_path_drops_it():
    ids = '<identifiers><isin value="000000000000"/><ticker value="ABC"/></identifiers>'
    _, pos = parse_filing(minimal_nport(sec_extra=ids), "acc", "1", "2026-11-01")
    assert pos[0]["isin"] is None and pos[0]["ticker"] == "ABC"
    ids = '<identifiers><isin value="US0378331005"/></identifiers>'
    _, pos = parse_filing(minimal_nport(sec_extra=ids), "acc", "1", "2026-11-01")
    assert pos[0]["isin"] == "US0378331005"
