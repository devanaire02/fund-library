import csv
import io
import json
import zipfile
from datetime import date

import pytest

from pipeline import edgar, fees, net, store
from pipeline.fees import fix_precision, parse_rr, tcr
from tests.helpers import ROOT

FIX = ROOT / "tests" / "fixtures"
RR = FIX / "rr"


def read(p):
    return p.read_bytes()


def _header(name):
    return RR.joinpath(f"{name}.tsv").read_text(encoding="utf-8").splitlines()[0].split("\t")


def cls_of(ticker):
    rows = list(csv.DictReader((RR / "scn.tsv").read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    return next(r["classid"] for r in rows if r["ticker"] == ticker)


def by_class(rows, class_id):
    return next(r for r in rows if r["class_id"] == class_id)


def only(rows):
    assert len(rows) == 1, rows
    return rows[0]


def fact(tag, value, adsh="A1", series="S1", cls="C1", measure="", qtrs=0, uom="pure", ddate="20251231", document="Doc"):
    dims = f"Class={cls};DocumentInformationDocument={document};" + (f"PerformanceMeasure={measure};" if measure else "")
    return {"adsh": adsh, "tag": tag, "version": "oef/2024q3", "ddate": ddate, "qtrs": str(qtrs), "uom": uom, "series": series,
            "class": cls, "measure": measure, "document": document, "otherdims": dims, "value": repr(value)}


def txt(tag, value, adsh="A1", series="S1", cls="C1", ddate="20251231", document="Doc"):
    return {"adsh": adsh, "tag": tag, "version": "oef/2024q3", "ddate": ddate, "qtrs": "0", "series": series, "class": cls,
            "document": document, "otherdims": f"Class={cls};", "value": value}


def sub(adsh="A1", filed="2026-04-01", cik="111", instance="inst_htm.xml"):
    return {"adsh": adsh, "cik": cik, "name": "TEST TRUST", "form": "485BPOS", "filed": filed.replace("-", ""), "instance": instance}


def scn_row(adsh="A1", series="S1", cls="C1", ticker="TSTX", seriesname="Test Fund", classname="Class A"):
    return {"adsh": adsh, "seriesid": series, "seriesname": seriesname, "classid": cls, "classname": classname, "ticker": ticker}


def _write_tsv(folder, name, rows):
    header = _header(name)
    with (folder / f"{name}.tsv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_NONE, escapechar="\\")
        w.writerow(header)
        for r in rows:
            w.writerow([r.get(h, "") for h in header])


def write_rr(tmp_path, num=None, txt=None, scn=None, sub=None):
    folder = tmp_path / "rr"
    folder.mkdir(exist_ok=True)
    _write_tsv(folder, "num", num or [])
    _write_tsv(folder, "txt", txt or [])
    _write_tsv(folder, "scn", scn if scn is not None else [scn_row()])
    _write_tsv(folder, "sub", sub if sub is not None else [globals()["sub"]()])
    return folder


# ---- the brief's tests -------------------------------------------------

def test_real_ais():
    fees_, _, names = parse_rr(RR)
    r = by_class(fees_, cls_of("AIS"))
    assert (r["gross"], r["net"], r["turnover"]) == (0.0075, 0.0075, 0.08)


def test_net_defaults_to_gross(tmp_path):
    r = only(parse_rr(write_rr(tmp_path, num=[fact("ExpensesOverAssets", 0.0050)]))[0])
    assert r["net"] == 0.0050 and r["waiver"] is None


def test_waiver_and_end_date(tmp_path):
    folder = write_rr(tmp_path, num=[fact("ExpensesOverAssets", .0165), fact("NetExpensesOverAssets", .0091),
                                     fact("FeeWaiverOrReimbursementOverAssets", -.0074)],
                      txt=[txt("FeeWaiverOrReimbursementOverAssetsDateOfTermination", "2027-02-28")])
    r = only(parse_rr(folder)[0])
    assert (r["gross"], r["net"], r["waiver"], r["waiver_end"]) == (.0165, .0091, .0074, "2027-02-28")


def test_recoupment_waiver_is_stored_negative(tmp_path):
    num = [fact("ExpensesOverAssets", .0148), fact("NetExpensesOverAssets", .0150), fact("FeeWaiverOrReimbursementOverAssets", .0002)]
    r = only(parse_rr(write_rr(tmp_path, num=num))[0])
    assert (r["gross"], r["net"], r["waiver"]) == (.0148, .0150, -.0002)


def test_fields_never_mix_across_filings(tmp_path):
    num = [fact("ExpensesOverAssets", .0165, adsh="A1"), fact("NetExpensesOverAssets", .0091, adsh="A1"),
           fact("FeeWaiverOrReimbursementOverAssets", -.0074, adsh="A1"), fact("ExpensesOverAssets", .0150, adsh="A2")]
    r = only(parse_rr(write_rr(tmp_path, num=num, sub=[sub("A1", filed="2025-04-01"), sub("A2", filed="2026-04-01", cik="222")]))[0])
    assert (r["gross"], r["net"], r["waiver"]) == (.0150, .0150, None)
    assert r["filed"] == "2026-04-01" and r["url"] == "https://www.sec.gov/Archives/edgar/data/222/A2/"


def test_filing_without_gross_does_not_win(tmp_path):
    num = [fact("ExpensesOverAssets", .0100, adsh="A1"), fact("PortfolioTurnoverRate", .5, adsh="A2")]
    r = only(parse_rr(write_rr(tmp_path, num=num, sub=[sub("A1", filed="2025-04-01"), sub("A2", filed="2026-04-01")]))[0])
    assert (r["gross"], r["turnover"], r["filed"]) == (.0100, None, "2025-04-01")


def test_returns_come_from_one_filing(tmp_path):
    num = [fact("AvgAnnlRtrPct", .10, qtrs=4, adsh="A1"), fact("AvgAnnlRtrPct", .20, qtrs=20, adsh="A1"),
           fact("AvgAnnlRtrPct", .30, qtrs=4, adsh="A2")]
    rows = parse_rr(write_rr(tmp_path, num=num, sub=[sub("A1", filed="2025-04-01"), sub("A2", filed="2026-04-01")]))[1]
    assert [(r["years"], r["before_tax"]) for r in rows] == [(1, .30)]


def test_duplicate_facts_pick_is_order_independent(tmp_path):
    rows = [fact("ExpenseExampleYear01", 90.0, uom="USD", ddate="20250101"), fact("ExpenseExampleYear01", 70.0, uom="USD", ddate="20251231"),
            fact("ExpenseExampleYear01", 50.0, uom="USD", ddate="20251231", document="Other"),
            dict(fact("ExpenseExampleYear01", 10.0, uom="USD", ddate="20251231"), otherdims="Class=C1;Extra=Y;"),
            fact("ExpensesOverAssets", .01)]
    got = set()
    for i, order in enumerate([rows, rows[::-1], rows[2:] + rows[:2]]):
        (tmp_path / str(i)).mkdir()
        got.add(parse_rr(write_rr(tmp_path / str(i), num=order))[0][0]["ex10"])
    assert got == {70.0}  # headline facts only, latest ddate, then lowest document


def test_negative_zero_waiver_is_zero(tmp_path):
    num = [fact("ExpensesOverAssets", .01), fact("NetExpensesOverAssets", .01), fact("FeeWaiverOrReimbursementOverAssets", 0.0)]
    r = only(parse_rr(write_rr(tmp_path, num=num))[0])
    assert str(r["waiver"]) == "0.0"


def test_newest_filing_wins(tmp_path):
    folder = write_rr(tmp_path, num=[fact("ExpensesOverAssets", .0060, adsh="A1"), fact("ExpensesOverAssets", .0058, adsh="A2")],
                      sub=[sub("A1", filed="2025-04-01"), sub("A2", filed="2026-04-01")])
    assert only(parse_rr(folder)[0])["gross"] == .0058


def test_precision_fix_fxaix():
    row = {"class_id": cls_of("FXAIX"), "gross": 0.0001, "net": 0.0001}
    assert fix_precision(row, read(FIX / "fxaix_instance.xml"))["gross"] == pytest.approx(0.00015)


def test_tcr():
    assert tcr(0.10, 0.09) == pytest.approx(0.0090909, rel=1e-4)


def test_tcr_minus_one_is_unknown():
    assert tcr(-1.0, -0.79) is None
    assert tcr(-4.5, None) is None
    assert tcr(0.05, -1.0) is None


def test_tcr_non_finite_is_unknown():
    nan, inf = float("nan"), float("inf")
    for b, a in [(nan, 0.05), (0.05, nan), (inf, 0.05), (0.05, inf), (-inf, 0.05), (0.05, -inf)]:
        assert tcr(b, a) is None


def test_tcr_unit_mistake_is_unknown():
    assert tcr(14.31, 0.1226) is None
    assert tcr(6.36, 4.34) is None


def test_tcr_after_above_before_is_unknown():
    assert tcr(0.1788, 1.6479) is None
    assert tcr(0.0118, 0.0961) is None


def test_tcr_band_edges():
    assert tcr(0.10, 0.1055) == pytest.approx(-0.005, abs=1e-9)
    assert tcr(0.1198, -0.0988) == pytest.approx(0.1952, abs=1e-3)
    assert tcr(0.1198, -0.0988) == 1 - (1 - 0.0988) / (1 + 0.1198)   # unchanged: no rounding or clamping
    assert tcr(0.10, 0.09) == pytest.approx(0.0090909, rel=1e-4)


# ---- more parse_rr -----------------------------------------------------

def test_real_rows_and_names():
    fees_, _, names = parse_rr(RR)
    v = by_class(fees_, cls_of("VTSAX"))
    assert (v["gross"], v["net"], v["b12"], v["ex10"]) == (0.0004, 0.0004, 0.0, 4.0)
    assert v["url"] == "https://www.sec.gov/Archives/edgar/data/36405/000003640526000181/" and v["filed"] == "2026-04-28"
    assert v["series_id"] == "S000002848"
    g = by_class(fees_, cls_of("GFIRX"))
    assert (g["gross"], g["net"], g["waiver"], g["aff"]) == (0.0165, 0.0091, 0.0074, 0.0023)
    a = by_class(fees_, cls_of("AGTHX"))
    assert a["deferred_load"] == 0.01 and a["b12"] == 0.0024
    assert by_class(fees_, cls_of("FXAIX"))["turnover"] == 0.03
    assert names[cls_of("VTI")] == "Vanguard Total Stock Market Index Fund — ETF Shares"


def test_returns_years_1_5_10_and_after_tax_excludes_sales():
    _, rets, _ = parse_rr(RR)
    vti = {r["years"]: r for r in rets if r["class_id"] == cls_of("VTI")}
    assert set(vti) == {1, 5, 10}
    assert (vti[1]["before_tax"], vti[5]["before_tax"], vti[10]["before_tax"]) == (0.1714, 0.1308, 0.1425)
    assert (vti[1]["after_dist"], vti[5]["after_dist"], vti[10]["after_dist"]) == (0.1679, 0.1269, 0.1378)
    assert vti[1]["filed"] == "2026-04-28"
    vtsax = {r["years"]: r for r in rets if r["class_id"] == cls_of("VTSAX")}
    assert vtsax[10]["before_tax"] == 0.1424 and vtsax[10]["after_dist"] == 0.1378
    assert not any(r["years"] not in (1, 5, 10) for r in rets)  # 208 quarters (inception) is not a year row


def test_only_sales_member_leaves_after_dist_unknown(tmp_path):
    num = [fact("AvgAnnlRtrPct", .10, qtrs=4), fact("AvgAnnlRtrPct", .05, qtrs=4, measure="AfterTaxesOnDistributionsAndSales")]
    r = only(parse_rr(write_rr(tmp_path, num=num))[1])
    assert (r["years"], r["before_tax"], r["after_dist"]) == (1, .10, None)
    num.append(fact("AvgAnnlRtrPct", .09, qtrs=4, measure="AfterTaxesOnDistributions"))
    r = only(parse_rr(write_rr(tmp_path, num=num))[1])
    assert (r["before_tax"], r["after_dist"]) == (.10, .09)


def test_oef_has_no_market_price_as_before_tax(tmp_path):
    num = [fact("AvgAnnlRtrPct", .20, qtrs=20, measure="BasedonMarketPrice")]
    assert parse_rr(write_rr(tmp_path, num=num))[1] == []


def test_unknown_stays_none(tmp_path):
    r = only(parse_rr(write_rr(tmp_path, num=[fact("ExpensesOverAssets", .01)]))[0])
    assert r["waiver"] is None and r["b12"] is None and r["turnover"] is None and r["front_load"] is None and r["ex10"] is None


def test_waiver_without_net_does_not_invent_net(tmp_path):
    num = [fact("ExpensesOverAssets", .0165), fact("FeeWaiverOrReimbursementOverAssets", -.0074)]
    r = only(parse_rr(write_rr(tmp_path, num=num))[0])
    assert r["gross"] == .0165 and r["net"] is None and r["waiver"] == .0074


def test_instance_fee_facts_fxaix():
    rows = fees.instance_fee_facts(read(FIX / "fxaix_instance.xml"))
    r = by_class(rows, "C000100045")
    assert (r["gross"], r["net"], r["b12"], r["turnover"], r["ex10"]) == (0.00015, 0.00015, 0.0, 0.03, 2.0)
    assert r["series_id"] == "S000006027"


def test_precision_fix_leaves_normal_values():
    row = {"class_id": "C000100045", "gross": 0.0045, "net": 0.0045}
    assert fix_precision(row, read(FIX / "fxaix_instance.xml")) == row
    other = {"class_id": "C999", "gross": 0.0001, "net": 0.0001}
    assert fix_precision(other, read(FIX / "fxaix_instance.xml")) == other


# ---- refresh_monthly ---------------------------------------------------

BASE = "https://www.sec.gov/files/dera/data/mutual-fund-prospectus-risk/return-summary-data-sets/"


def make_zip(tmp_path, name, **kw):
    folder = write_rr(tmp_path / name, **kw) if (tmp_path / name).exists() else None
    if folder is None:
        (tmp_path / name).mkdir()
        folder = write_rr(tmp_path / name, **kw)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for t in ("sub", "num", "txt", "scn", "tag"):
            p = folder / f"{t}.tsv" if (folder / f"{t}.tsv").exists() else RR / "tag.tsv"
            z.write(p, f"{t}.tsv")
    return buf.getvalue()


@pytest.fixture
def conn(tmp_path):
    c = store.connect(str(tmp_path / "lib.db"))
    c.executemany("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, name, asset, src) VALUES (?,?,?,?,?,?,?,?)",
                  [("TSTX", "S1", "C1", "111", "mf", None, None, "sec_mf"),
                   ("SPY", "C:884394", "X:SPY", "884394", "etf", "SPDR S&P 500 ETF Trust", None, "override")])
    yield c
    c.close()


@pytest.fixture
def fresh(tmp_path):
    made = []

    def make():
        c = store.connect(str(tmp_path / f"f{len(made)}.db"))
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def stub(monkeypatch, zips, extra=None):
    asked = []

    def fake_get(url, **kw):
        asked.append(url)
        if url in zips:
            return zips[url]
        if extra and url in extra:
            v = extra[url]
            if isinstance(v, Exception):
                raise v
            return v
        raise net.FetchError(404, url)

    monkeypatch.setattr(net, "get", fake_get)
    monkeypatch.setattr(fees, "_today", lambda: date(2026, 12, 19))
    return asked


NO_OVR = {"funds": {}}


def loaded_through(conn, month):
    """A database the current loader has already read up to `month` (so no reload is due)."""
    store.set_meta(conn, "rr_loader", fees.RR_LOADER)
    store.set_meta(conn, "rr_loaded", month)


def test_monthly_sets_rr_loaded_to_newest_loaded_month(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-09")
    z = make_zip(tmp_path, "m10", num=[fact("ExpensesOverAssets", .0060), fact("AvgAnnlRtrPct", .1, qtrs=4)])
    z11 = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055), fact("AvgAnnlRtrPct", .2, qtrs=4)],
                   sub=[sub("A1", filed="2026-11-20")])
    asked = stub(monkeypatch, {BASE + "2026-10_rr1.zip": z, BASE + "2026-11_rr1.zip": z11})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert asked == [BASE + "2026-10_rr1.zip", BASE + "2026-11_rr1.zip", BASE + "2026-12_rr1.zip"]  # December is not out yet
    assert store.get_meta(conn, "rr_loaded") == "2026-11"
    row = conn.execute("SELECT gross, net, filed, src, url FROM fees WHERE class_id='C1'").fetchone()
    assert row == (0.0055, 0.0055, "2026-11-20", "sec_rr", "https://www.sec.gov/Archives/edgar/data/111/A1/")
    assert conn.execute("SELECT before_tax FROM returns WHERE class_id='C1' AND years=1").fetchone() == (0.2,)
    assert conn.execute("SELECT name FROM tickers WHERE ticker='TSTX'").fetchone() == ("Test Fund — Class A",)
    assert out["months"] == ["2026-10", "2026-11"] and out["fees"] == 2


def test_monthly_older_filing_does_not_replace_newer(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-10")
    conn.execute("INSERT INTO fees(class_id, gross, net, filed, src) VALUES ('C1', .004, .004, '2026-12-01', 'sec_xbrl')")
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)], sub=[sub("A1", filed="2026-11-20")])
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(conn)
    assert conn.execute("SELECT gross, src FROM fees WHERE class_id='C1'").fetchone() == (.004, "sec_xbrl")


def test_monthly_first_run_starts_18_months_back_and_all_404_leaves_meta(tmp_path, monkeypatch, conn):
    asked = stub(monkeypatch, {})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(conn)
    monthly = [u for u in asked if len(u) == len(BASE + "2025-06_rr1.zip") and u[len(BASE) + 4] == "-"]
    assert monthly[0] == BASE + "2025-06_rr1.zip" and monthly[-1] == BASE + "2026-12_rr1.zip" and len(monthly) == 19
    # plus each ended quarter's file and the past year's file, once each
    assert len(asked) == 19 + 6 + 1
    assert store.get_meta(conn, "rr_loaded") is None


def test_monthly_404_gap_in_the_middle_is_skipped(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-08")
    z = make_zip(tmp_path, "m10", num=[fact("ExpensesOverAssets", .0060)])
    stub(monkeypatch, {BASE + "2026-10_rr1.zip": z})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(conn)
    assert store.get_meta(conn, "rr_loaded") == "2026-10"
    assert conn.execute("SELECT gross FROM fees WHERE class_id='C1'").fetchone() == (0.006,)


def test_monthly_server_error_stops_and_keeps_progress(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-08")
    z = make_zip(tmp_path, "m09", num=[fact("ExpensesOverAssets", .0060)])
    stub(monkeypatch, {BASE + "2026-09_rr1.zip": z}, extra={BASE + "2026-10_rr1.zip": net.FetchError(503, "u")})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert store.get_meta(conn, "rr_loaded") == "2026-09" and out["error"]


def test_monthly_corrupt_zip_stops_with_nothing_written(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-09")
    stub(monkeypatch, {BASE + "2026-10_rr1.zip": b"not a zip at all"})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert out["error"] and out["months"] == []
    assert store.get_meta(conn, "rr_loaded") == "2026-09"
    assert conn.execute("SELECT COUNT(*) FROM fees").fetchone() == (0,) and conn.execute("SELECT COUNT(*) FROM returns").fetchone() == (0,)


def test_monthly_overrides_applied_last(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-10")
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)])
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z})
    ovr = {"funds": {"SPY": {"kind": "etf", "series_key": "C:884394", "cik": "884394", "name": "SPDR S&P 500 ETF Trust",
                             "fees": {"gross": 0.000945, "net": 0.000945}, "src": "https://x/spy", "checked": "2026-12-19"},
                     "CCLFX": {"kind": "mf", "series_key": "S1", "class_id": "C1", "cik": "111", "name": "X",
                               "fees": {"gross": 0.02, "net": 0.02, "int_borrow": 0.005}, "src": "https://x/c", "checked": "2026-12-19"}}}
    monkeypatch.setattr(fees, "_load_overrides", lambda: ovr)
    fees.refresh_monthly(conn)
    spy = conn.execute("SELECT gross, net, waiver, turnover, int_borrow, src FROM fees WHERE class_id='X:SPY'").fetchone()
    assert spy == (0.000945, 0.000945, None, None, None, "override")
    c1 = conn.execute("SELECT gross, int_borrow, src FROM fees WHERE class_id='C1'").fetchone()
    assert c1 == (0.02, 0.005, "override")  # the SEC row loaded a moment ago is replaced
    assert conn.execute("SELECT name FROM tickers WHERE ticker='SPY'").fetchone() == ("SPDR S&P 500 ETF Trust",)


def test_monthly_precision_fix_from_instance(tmp_path, monkeypatch, fresh):
    c = fresh()
    loaded_through(c, "2026-10")
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0001, series="S000006027", cls="C000100045"),
                                       fact("ExpensesOverAssets", .0001, series="S000006027", cls="C000999999")],
                 scn=[scn_row(series="S000006027", cls="C000100045"), scn_row(series="S000006027", cls="C000999999", ticker="ZZZ")])
    inst = "https://www.sec.gov/Archives/edgar/data/111/A1/inst_htm.xml"
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z}, extra={inst: read(FIX / "fxaix_instance.xml")})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(c)
    assert c.execute("SELECT gross, net FROM fees WHERE class_id='C000100045'").fetchone() == (pytest.approx(0.00015), pytest.approx(0.00015))
    # the other class is not in that instance: the data-set value stays
    assert c.execute("SELECT gross FROM fees WHERE class_id='C000999999'").fetchone() == (0.0001,)


def test_monthly_instance_fetch_failure_keeps_dataset_value(tmp_path, monkeypatch, fresh):
    c = fresh()
    loaded_through(c, "2026-10")
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0001)])
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z},
         extra={"https://www.sec.gov/Archives/edgar/data/111/A1/inst_htm.xml": net.FetchError(500, "u")})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(c)
    assert c.execute("SELECT gross FROM fees WHERE class_id='C1'").fetchone() == (0.0001,)


# ---- refresh_daily -----------------------------------------------------

IDX = """Description:           Daily Index of EDGAR Dissemination Feed by Form Type
Last Data Received:    Dec 18, 2026
 
Form Type   Company Name                                                  CIK
      Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
485BPOS          BAD TRUST                                                     111         20261218    edgar/data/111/0000000111-26-000001.txt
485BPOS          GOOD TRUST                                                    222         20261218    edgar/data/222/0000000222-26-000002.txt
497              OTHER TRUST                                                   333         20261218    edgar/data/333/0000000333-26-000003.txt
N-CSR            GOOD TRUST                                                    222         20261218    edgar/data/222/0000000222-26-000004.txt
"""


def test_daily_skips_a_bad_filing_and_keeps_going(tmp_path, monkeypatch, fresh):
    c = fresh()
    c.executemany("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, src) VALUES (?,?,?,?,?,?)",
                  [("BADX", "S000000111", "C000000111", "111", "mf", "sec_mf"),
                   ("FXAIX", "S000006027", "C000100045", "222", "mf", "sec_mf"),
                   ("DONE", "S000000333", "C000000333", "333", "mf", "sec_mf")])
    c.execute("INSERT INTO fees(class_id, gross, net, filed, src) VALUES ('C000000333', .01, .01, '2026-01-01', 'sec_rr')")
    folder222 = "https://www.sec.gov/Archives/edgar/data/222/000000022226000002/"
    listing = json.dumps({"directory": {"item": [{"name": "0000000222-26-000002-index.htm"}, {"name": "d1.htm"},
                                                  {"name": "fmr-20260429.xsd"}, {"name": "fmr20260429_htm.xml"}]}}).encode()
    asked = stub(monkeypatch, {},
                 extra={"https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/form.20261218.idx": IDX.encode(),
                        "https://www.sec.gov/Archives/edgar/data/111/000000011126000001/index.json": net.FetchError(500, "x"),
                        folder222 + "index.json": listing,
                        folder222 + "fmr20260429_htm.xml": read(FIX / "fxaix_instance.xml")})
    n = fees.refresh_daily(c, date(2026, 12, 18))
    assert n == 1
    row = c.execute("SELECT gross, net, turnover, src, filed, url FROM fees WHERE class_id='C000100045'").fetchone()
    assert row == (0.00015, 0.00015, 0.03, "sec_xbrl", "2026-12-18", folder222)
    assert not any("/333/" in u for u in asked)  # CIK 333 has fees for every class: not fetched
    assert c.execute("SELECT COUNT(*) FROM fees").fetchone() == (2,)


def _daily_setup(monkeypatch, c, stored_filed):
    c.execute("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, src) VALUES ('FXAIX','S000006027','C000100045','222','mf','sec_mf')")
    c.execute("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, src) VALUES ('NEWX','S000006027','C000777777','222','mf','sec_mf')")
    c.execute("INSERT INTO fees(class_id, gross, net, filed, src) VALUES ('C000100045', .0005, .0005, ?, 'sec_rr')", (stored_filed,))
    folder222 = "https://www.sec.gov/Archives/edgar/data/222/000000022226000002/"
    listing = json.dumps({"directory": {"item": [{"name": "x_htm.xml"}]}}).encode()
    stub(monkeypatch, {}, extra={"https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/form.20261218.idx": IDX.encode(),
                                 "https://www.sec.gov/Archives/edgar/data/111/000000011126000001/index.json": net.FetchError(404, "x"),
                                 folder222 + "index.json": listing, folder222 + "x_htm.xml": read(FIX / "fxaix_instance.xml")})


def test_daily_newer_filing_replaces_older_row(tmp_path, monkeypatch, fresh):
    c = fresh()
    _daily_setup(monkeypatch, c, "2026-10-01")
    assert fees.refresh_daily(c, date(2026, 12, 18)) == 1
    assert c.execute("SELECT gross, src, filed FROM fees WHERE class_id='C000100045'").fetchone() == (0.00015, "sec_xbrl", "2026-12-18")


def test_daily_older_filing_does_not_replace_newer_row(tmp_path, monkeypatch, fresh):
    c = fresh()
    _daily_setup(monkeypatch, c, "2026-12-19")
    assert fees.refresh_daily(c, date(2026, 12, 18)) == 0
    assert c.execute("SELECT gross, src FROM fees WHERE class_id='C000100045'").fetchone() == (.0005, "sec_rr")


def test_daily_protects_override_rows(tmp_path, monkeypatch, fresh):
    c = fresh()
    _daily_setup(monkeypatch, c, "2026-10-01")
    c.execute("UPDATE fees SET src='override', filed='2026-01-01'")
    assert fees.refresh_daily(c, date(2026, 12, 18)) == 0
    assert c.execute("SELECT src FROM fees WHERE class_id='C000100045'").fetchone() == ("override",)


def test_daily_caps_at_200_filings(tmp_path, monkeypatch, fresh):
    c = fresh()
    c.execute("INSERT INTO tickers(ticker, series_key, class_id, cik, kind, src) VALUES ('AAAX','S1','C1','222','mf','sec_mf')")
    lines = "\n".join(f"485BPOS          GOOD TRUST                                                    222         20261218    edgar/data/222/0000000222-26-{i:06d}.txt"
                      for i in range(1, 251))
    idx = IDX.split("485BPOS")[0] + lines + "\n"
    asked = stub(monkeypatch, {}, extra={"https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/form.20261218.idx": idx.encode()})
    assert fees.refresh_daily(c, date(2026, 12, 18)) == 0
    assert sum(u.endswith("index.json") for u in asked) == 200


def test_a_tickerinside_fee_row_never_blocks_a_later_sec_row(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-10")
    # TickerInside's row carries a date later than the filing it republishes
    conn.execute("INSERT INTO fees(class_id, gross, net, filed, src) VALUES ('C1', .009, .009, '2026-12-15', 'tickerinside')")
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)], sub=[sub("A1", filed="2026-11-20")])
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(conn)
    assert conn.execute("SELECT gross, filed, src FROM fees WHERE class_id='C1'").fetchone() == (0.0055, "2026-11-20", "sec_rr")


def test_a_sec_row_still_does_not_replace_a_newer_sec_row(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-10")
    conn.execute("INSERT INTO fees(class_id, gross, net, filed, src) VALUES ('C1', .004, .004, '2026-12-01', 'sec_rr')")
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)], sub=[sub("A1", filed="2026-11-20")])
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(conn)
    assert conn.execute("SELECT gross, src FROM fees WHERE class_id='C1'").fetchone() == (.004, "sec_rr")


def test_monthly_reports_a_failed_month_in_error(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-10")
    stub(monkeypatch, {}, extra={BASE + "2026-11_rr1.zip": net.FetchError(503, "u")})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert out["error"] and "2026-11" in out["error"]


# ---- quarter and year files (the SEC keeps only the last months as monthly files) ----

def _q(name):
    return BASE + name + "_rr1.zip"


def test_first_run_loads_quarter_files_for_old_months_and_monthly_for_recent(tmp_path, monkeypatch, conn):
    zips = {}
    for i, q in enumerate(["2025q2", "2025q3", "2025q4", "2026q1", "2026q2", "2026q3"]):
        zips[_q(q)] = make_zip(tmp_path, q, num=[fact("ExpensesOverAssets", 0.0100 - i * 0.0005)],
                               sub=[sub("A1", filed=f"2026-0{i + 1}-15")])
    zips[_q("2026-10")] = make_zip(tmp_path, "m10", num=[fact("ExpensesOverAssets", .0060)], sub=[sub("A1", filed="2026-10-20")])
    zips[_q("2026-11")] = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)], sub=[sub("A1", filed="2026-11-20")])
    asked = stub(monkeypatch, zips)
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert out["error"] is None
    assert out["files"] == ["2025q2", "2025q3", "2025q4", "2026q1", "2026q2", "2026q3", "2026-10", "2026-11"]
    assert len(asked) == len(set(asked))                          # each file at most once
    assert store.get_meta(conn, "rr_loaded") == "2026-11"
    assert conn.execute("SELECT gross, filed FROM fees WHERE class_id='C1'").fetchone() == (0.0055, "2026-11-20")
    # December's monthly file is not out yet, and its quarter has not ended: no quarter file is asked for
    assert out["skipped"] == ["2026-12"] and _q("2026q4") not in asked


def test_a_month_whose_monthly_file_is_missing_falls_back_to_its_quarter(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2026-06")
    z = make_zip(tmp_path, "q3", num=[fact("ExpensesOverAssets", .0070)], sub=[sub("A1", filed="2026-09-01")])
    asked = stub(monkeypatch, {_q("2026q3"): z})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert asked[:2] == [_q("2026-07"), _q("2026q3")]
    # August and September are in the quarter file already loaded: their monthly files are not asked for
    assert asked.count(_q("2026q3")) == 1 and _q("2026-08") not in asked and _q("2026-09") not in asked
    assert out["files"] == ["2026q3"] and out["months"] == ["2026-07", "2026-08", "2026-09"]
    assert store.get_meta(conn, "rr_loaded") == "2026-09"
    assert conn.execute("SELECT gross FROM fees WHERE class_id='C1'").fetchone() == (0.007,)


def test_a_past_year_with_no_quarter_file_falls_back_to_the_year_file(tmp_path, monkeypatch, conn):
    loaded_through(conn, "2024-10")
    monkeypatch.setattr(fees, "_today", lambda: date(2025, 3, 10))
    z = make_zip(tmp_path, "y24", num=[fact("ExpensesOverAssets", .0080)], sub=[sub("A1", filed="2024-12-01")])
    asked = []

    def fake_get(url, **kw):
        asked.append(url)
        if url == _q("2024"):
            return z
        raise net.FetchError(404, url)
    monkeypatch.setattr(net, "get", fake_get)
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert asked[:3] == [_q("2024-11"), _q("2024q4"), _q("2024")]
    assert len(asked) == len(set(asked)) and _q("2024-12") not in asked      # December is in the year file
    assert out["files"] == ["2024"] and store.get_meta(conn, "rr_loaded") == "2024-12"
    # 2025: months not out, 2025q1 not over yet, and the year is not past: nothing else is asked
    assert _q("2025q1") not in asked and _q("2025") not in asked


def test_each_fallback_file_is_fetched_once_even_when_missing(tmp_path, monkeypatch, conn):
    asked = stub(monkeypatch, {})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert len(asked) == len(set(asked))
    assert asked.count(_q("2025q3")) == 1 and asked.count(_q("2025")) == 1
    assert _q("2026") not in asked                                # this year is not over
    assert out["files"] == [] and store.get_meta(conn, "rr_loaded") is None


def test_monthly_logs_files_loaded_and_skipped(tmp_path, monkeypatch, conn, caplog):
    loaded_through(conn, "2026-09")
    z = make_zip(tmp_path, "m10", num=[fact("ExpensesOverAssets", .0060)])
    stub(monkeypatch, {_q("2026-10"): z})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    with caplog.at_level("INFO", logger="pipeline.fees"):
        fees.refresh_monthly(conn)
    line = next(r.getMessage() for r in caplog.records if "loaded" in r.getMessage())
    assert "2026-10" in line and "2026-11" in line and "2026-12" in line


# ---- refresh_daily: days with no index ----------------------------------

def _idx_url(d):
    return f"https://www.sec.gov/Archives/edgar/daily-index/{d.year}/QTR{(d.month - 1) // 3 + 1}/form.{d:%Y%m%d}.idx"


def test_daily_missing_index_is_skipped(tmp_path, monkeypatch, fresh):
    c = fresh()
    stub(monkeypatch, {}, extra={_idx_url(date(2026, 10, 12)): net.FetchError(403, "x")})
    assert fees.refresh_daily(c, date(2026, 10, 12)) == 0


def test_daily_three_missing_weekdays_in_a_row_is_an_outage(tmp_path, monkeypatch, fresh):
    c = fresh()
    days = [date(2026, 10, 9), date(2026, 10, 10), date(2026, 10, 11), date(2026, 10, 12)]   # Fri, Sat, Sun, Mon
    stub(monkeypatch, {}, extra={_idx_url(d): net.FetchError(403, "x") for d in days})
    for d in days:                    # the weekend does not count
        fees.refresh_daily(c, d)
    stub(monkeypatch, {}, extra={_idx_url(date(2026, 10, 13)): net.FetchError(404, "x")})
    with pytest.raises(edgar.IndexOutage):
        fees.refresh_daily(c, date(2026, 10, 13))


def test_daily_found_index_clears_the_misses(tmp_path, monkeypatch, fresh):
    c = fresh()
    stub(monkeypatch, {}, extra={_idx_url(date(2026, 10, 12)): net.FetchError(403, "x"),
                                 _idx_url(date(2026, 10, 13)): net.FetchError(403, "x"),
                                 _idx_url(date(2026, 10, 14)): IDX.encode(),
                                 _idx_url(date(2026, 10, 15)): net.FetchError(403, "x")})
    for d in (date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14), date(2026, 10, 15)):
        fees.refresh_daily(c, d)      # no outage: the 14th had an index


def test_daily_other_status_still_fails(tmp_path, monkeypatch, fresh):
    c = fresh()
    stub(monkeypatch, {}, extra={_idx_url(date(2026, 10, 12)): net.FetchError(401, "x")})
    with pytest.raises(net.FetchError):
        fees.refresh_daily(c, date(2026, 10, 12))



def test_the_zip_body_is_not_held_by_any_caller_while_it_is_parsed(tmp_path, monkeypatch, conn):
    # a quarter or year zip is large: once extracted, nothing up the stack may keep it alive during the parse
    import sys
    z = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)])
    stub(monkeypatch, {BASE + "2026-11_rr1.zip": z})
    monkeypatch.setattr(fees, "_today", lambda: date(2026, 11, 20))
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    loaded_through(conn, "2026-10")
    real = fees.parse_rr
    held = []

    def parse(folder):
        f = sys._getframe(1)
        while f is not None:
            if f.f_globals.get("__name__") == "pipeline.fees":
                held.extend(k for k, v in f.f_locals.items() if v is z)
            f = f.f_back
        return real(folder)
    monkeypatch.setattr(fees, "parse_rr", parse)
    out = fees.refresh_monthly(conn)
    assert out["files"] == ["2026-11"] and held == []


# ---- the loader version: months read by an older loader are read again once ----

def _old_months_sec(tmp_path):
    zips = {_q(q): make_zip(tmp_path, q, num=[fact("ExpensesOverAssets", 0.0100)], sub=[sub("A1", filed="2026-01-15")])
            for q in ["2025q2", "2025q3", "2025q4", "2026q1", "2026q2", "2026q3"]}
    zips[_q("2026-10")] = make_zip(tmp_path, "m10", num=[fact("ExpensesOverAssets", .0060)], sub=[sub("A1", filed="2026-10-20")])
    zips[_q("2026-11")] = make_zip(tmp_path, "m11", num=[fact("ExpensesOverAssets", .0055)], sub=[sub("A1", filed="2026-11-20")])
    return zips


def test_loader_change_rereads_old_months(tmp_path, monkeypatch, conn):
    store.set_meta(conn, "rr_loaded", "2026-11")             # what the first live run left: no rr_loader, months skipped
    # a class that only the quarter files carry: its fee can only appear if the old months are read again
    zips = _old_months_sec(tmp_path)
    zips[_q("2025q4")] = make_zip(tmp_path, "q4only", num=[fact("ExpensesOverAssets", .0123)], sub=[sub("A1", filed="2025-12-15")])
    asked = stub(monkeypatch, zips)
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert out["error"] is None and _q("2025q4") in asked and out["files"][0] == "2025q2"
    assert store.get_meta(conn, "rr_loader") == fees.RR_LOADER
    assert store.get_meta(conn, "rr_loaded") == "2026-11"
    assert conn.execute("SELECT COUNT(*) FROM fees WHERE class_id='C1'").fetchone() == (1,)


def test_loader_change_logs_once(tmp_path, monkeypatch, conn, caplog):
    store.set_meta(conn, "rr_loaded", "2026-11")
    stub(monkeypatch, _old_months_sec(tmp_path))
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    with caplog.at_level("INFO", logger="pipeline.fees"):
        fees.refresh_monthly(conn)
        fees.refresh_monthly(conn)
    lines = [r.getMessage() for r in caplog.records if "loader changed" in r.getMessage()]
    assert len(lines) == 1 and f"none -> {fees.RR_LOADER}" in lines[0] and "18 months" in lines[0]


def test_current_loader_does_not_reread(tmp_path, monkeypatch, conn):
    store.set_meta(conn, "rr_loader", fees.RR_LOADER)
    store.set_meta(conn, "rr_loaded", "2026-11")
    asked = stub(monkeypatch, {})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    fees.refresh_monthly(conn)
    assert asked == [_q("2026-12")]
    assert store.get_meta(conn, "rr_loaded") == "2026-11"


def test_reset_survives_a_failed_file(tmp_path, monkeypatch, conn):
    store.set_meta(conn, "rr_loaded", "2026-11")
    zips = _old_months_sec(tmp_path)
    del zips[_q("2025q4")]
    asked = stub(monkeypatch, zips, extra={_q("2025q4"): net.FetchError(503, "u")})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    out = fees.refresh_monthly(conn)
    assert out["error"] and "2025q4" in out["error"]
    assert store.get_meta(conn, "rr_loader") == fees.RR_LOADER
    assert store.get_meta(conn, "rr_loaded") == "2025-09"
    zips[_q("2025q4")] = make_zip(tmp_path, "q4", num=[fact("ExpensesOverAssets", .0100)], sub=[sub("A1", filed="2025-12-15")])
    asked = stub(monkeypatch, zips)                          # the error is gone
    out = fees.refresh_monthly(conn)
    assert out["error"] is None
    assert _q("2025-06") not in asked and _q("2025q2") not in asked and _q("2025q3") not in asked
    assert asked[0] == _q("2025-10")
    assert store.get_meta(conn, "rr_loaded") == "2026-11"


def test_restart_flag_rereads_even_with_current_loader(tmp_path, monkeypatch, conn, caplog):
    store.set_meta(conn, "rr_loader", fees.RR_LOADER)
    store.set_meta(conn, "rr_loaded", "2026-11")
    asked = stub(monkeypatch, {})
    monkeypatch.setattr(fees, "_load_overrides", lambda: NO_OVR)
    with caplog.at_level("INFO", logger="pipeline.fees"):
        fees.refresh_monthly(conn, restart=True)
    assert asked[0] == _q("2025-06")
    assert store.get_meta(conn, "rr_loader") == fees.RR_LOADER
    assert any("restart" in r.getMessage() for r in caplog.records)


def test_delete_meta_removes_the_row(conn):
    store.set_meta(conn, "k", "v")
    store.delete_meta(conn, "k")
    assert store.get_meta(conn, "k") is None
    store.delete_meta(conn, "k")                              # absent: no error
