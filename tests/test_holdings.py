import csv
import json
import shutil
import zipfile
from datetime import date

import pytest

from pipeline import edgar, net, store
from pipeline import holdings
from pipeline.holdings import bulk_due, catch_up, daily, is_newer, load_bulk
from tests.helpers import ROOT

FIX = ROOT / "tests" / "fixtures"
NS = "http://www.sec.gov/edgar/nport"

REG_HEADER = ["ACCESSION_NUMBER", "CIK", "REGISTRANT_NAME", "FILE_NUM", "LEI", "ADDRESS1", "ADDRESS2", "CITY", "STATE",
              "COUNTRY", "ZIP", "PHONE"]


# ---- helpers -----------------------------------------------------------

@pytest.fixture(autouse=True)
def close_connections(monkeypatch):
    """Close every SQLite connection a test opens, so the suite stays clean under -W error."""
    opened, real = [], store.connect
    monkeypatch.setattr(store, "connect", lambda *a, **k: opened.append(real(*a, **k)) or opened[-1])
    yield
    for conn in opened:
        conn.close()


def fund(series_key, report_date="2026-09-30", form="NPORT-P", filed=None, **kw):
    f = {"series_key": series_key, "name": f"Fund {series_key}", "lei": None, "net_assets": 1e9, "report_date": report_date,
         "filed": filed or report_date, "form": form, "accession": f"acc-{series_key}-{report_date}-{form}", "url": "https://x",
         "dur": None, "ig": None}
    f.update(kw)
    return f


def pos(n):
    return {"n": n, "name": f"Holding {n}", "title": None, "lei": None, "cusip": None, "isin": None, "ticker": None,
            "pct": 0.01 * n, "value_usd": 1000.0 * n, "balance": None, "unit": None, "asset_cat": "EC", "issuer_cat": "CORP",
            "country": "US", "deriv_cat": None}


def idx_row(form, cik, acc):
    return {"form": form, "company": "X", "cik": cik, "date": "20261218", "path": f"edgar/data/{cik}/{acc}.txt"}


def nport_xml(series_id="S000012762", rep_pd="2026-09-30", n=3, series_name="Test Fund"):
    secs = "".join(f"<invstOrSec><name>Holding {i}</name><pctVal>1.0</pctVal></invstOrSec>" for i in range(1, n + 1))
    rep = f"<repPdDate>{rep_pd}</repPdDate>" if rep_pd else ""
    return (f'<?xml version="1.0"?><edgarSubmission xmlns="{NS}"><formData><genInfo>'
            f"<regName>Test Trust</regName><seriesName>{series_name}</seriesName><seriesId>{series_id}</seriesId>"
            f"<repPdEnd>2026-12-31</repPdEnd>{rep}</genInfo>"
            f"<fundInfo><netAssets>1000000</netAssets></fundInfo><invstOrSecs>{secs}</invstOrSecs></formData></edgarSubmission>").encode()


def zip_dir(folder, zip_path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.iterdir()):
            z.write(p, p.name)
    return zip_path


def write_tsv(path, header, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t", quoting=csv.QUOTE_NONE, escapechar="\\", lineterminator="\n")
        w.writerow(header)
        for r in rows:
            w.writerow([r.get(h, "") for h in header])


def read_tsv(name):
    with open(FIX / "bulk" / name, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def header_of(name):
    return (FIX / "bulk" / name).read_text(encoding="utf-8").splitlines()[0].split("\t")


def fixture_bulk(tmp_path, with_registrant=True):
    folder = tmp_path / "bulk"
    shutil.copytree(FIX / "bulk", folder)
    if with_registrant:
        write_tsv(folder / "REGISTRANT.tsv", REG_HEADER, [
            {"ACCESSION_NUMBER": "0000736054-26-000275", "CIK": "0000736054", "REGISTRANT_NAME": "VANGUARD STAR FUNDS"},
            {"ACCESSION_NUMBER": "0000752177-26-000400", "CIK": "0000752177", "REGISTRANT_NAME": "VANGUARD CHESTER FUNDS"},
            {"ACCESSION_NUMBER": "0000794105-26-000276", "CIK": "0000794105", "REGISTRANT_NAME": "VANGUARD BOND INDEX FUNDS"}])
    return folder


def fixture_zip(tmp_path, with_registrant=True):
    return zip_dir(fixture_bulk(tmp_path, with_registrant), tmp_path / "2026q3_nport.zip")


class Bulk:
    """Builds a small synthetic bulk set: filings, funds, holdings, identifiers, DV01 rows, registrants."""

    def __init__(self, tmp_path):
        self.dir = tmp_path / "synth"
        self.dir.mkdir()
        self.sub, self.info, self.hold, self.ident, self.irr, self.reg = [], [], [], [], [], []
        self._hid = 1000

    def filing(self, acc, series_id="S000000001", name="Test Fund", cik="111", rd="30-JUN-2026", filed="28-AUG-2026",
               form="NPORT-P", na="1000000", registrant=True, holdings=2, **info):
        self.sub.append({"ACCESSION_NUMBER": acc, "FILING_DATE": filed, "SUB_TYPE": form, "REPORT_ENDING_PERIOD": "31-DEC-2026",
                         "REPORT_DATE": rd, "IS_LAST_FILING": "N"})
        self.info.append({"ACCESSION_NUMBER": acc, "SERIES_NAME": name, "SERIES_ID": series_id, "NET_ASSETS": na, **info})
        if registrant:
            self.reg.append({"ACCESSION_NUMBER": acc, "CIK": cik, "REGISTRANT_NAME": "Test Trust"})
        for _ in range(holdings):
            self.holding(acc)

    def holding(self, acc, **kw):
        self._hid += 1
        row = {"ACCESSION_NUMBER": acc, "HOLDING_ID": str(self._hid), "ISSUER_NAME": f"Issuer {self._hid}", "CURRENCY_CODE": "USD",
               "CURRENCY_VALUE": "1000", "PERCENTAGE": "1.5", "ASSET_CAT": "EC", "ISSUER_TYPE": "CORP", "INVESTMENT_COUNTRY": "US"}
        row.update(kw)
        self.hold.append(row)
        return row["HOLDING_ID"]

    def write(self, name="2026q3_nport.zip", registrant=True):
        write_tsv(self.dir / "SUBMISSION.tsv", header_of("SUBMISSION.tsv"), self.sub)
        write_tsv(self.dir / "FUND_REPORTED_INFO.tsv", header_of("FUND_REPORTED_INFO.tsv"), self.info)
        write_tsv(self.dir / "FUND_REPORTED_HOLDING.tsv", header_of("FUND_REPORTED_HOLDING.tsv"), self.hold)
        write_tsv(self.dir / "IDENTIFIERS.tsv", header_of("IDENTIFIERS.tsv"), self.ident)
        write_tsv(self.dir / "INTEREST_RATE_RISK.tsv", header_of("INTEREST_RATE_RISK.tsv"), self.irr)
        if registrant:
            write_tsv(self.dir / "REGISTRANT.tsv", REG_HEADER, self.reg)
        return zip_dir(self.dir, self.dir.parent / name)


def db(tmp_path):
    return store.connect(str(tmp_path / "t.db"))


def count(c, sql, *args):
    return c.execute(sql, args).fetchone()[0]


# ---- is_newer ----------------------------------------------------------

def test_amendment_replaces_same_period(tmp_path):        # Review Focus 1
    orig = {"report_date": "2026-09-30", "filed": "2026-11-20", "form": "NPORT-P"}
    amend = {"report_date": "2026-09-30", "filed": "2026-12-02", "form": "NPORT-P/A"}
    assert is_newer(orig, amend) and not is_newer(amend, orig)
    c = store.connect(str(tmp_path / "t.db"))
    store.replace_fund(c, fund("S1", **orig), [pos(i) for i in range(5)])
    if is_newer(orig, amend):
        store.replace_fund(c, fund("S1", **amend), [pos(i) for i in range(4)])
    assert c.execute("select count(*) from positions where series_key='S1'").fetchone()[0] == 4


def test_older_period_ignored():
    assert not is_newer({"report_date": "2026-09-30", "filed": "2026-11-20", "form": "NPORT-P"},
                        {"report_date": "2026-06-30", "filed": "2026-12-01", "form": "NPORT-P"})


def test_is_newer_other_cases():
    base = {"report_date": "2026-09-30", "filed": "2026-11-20", "form": "NPORT-P"}
    assert is_newer(None, base)
    assert is_newer(base, {**base, "report_date": "2026-10-31"})
    assert is_newer(base, {**base, "filed": "2026-11-21"})            # same period and form, filed later
    assert not is_newer(base, dict(base))                              # identical
    assert not is_newer(base, {**base, "filed": "2026-11-01"})
    amend = {**base, "form": "NPORT-P/A", "filed": "2026-12-02"}
    assert is_newer(amend, {**amend, "filed": "2026-12-09"})           # a later amendment replaces an earlier one
    assert not is_newer(amend, {**amend, "filed": "2026-12-01"})       # an older amendment never replaces a newer one
    assert not is_newer(base, {**base, "report_date": None})           # no period: never newer
    assert is_newer({**base, "report_date": None}, base)


# ---- load_bulk ---------------------------------------------------------

def test_load_bulk_fixture(tmp_path):
    c = store.connect(str(tmp_path / "t.db"))
    load_bulk(c, fixture_zip(tmp_path))
    assert c.execute("select count(*) from positions where series_key='S000012762'").fetchone()[0] == 7
    assert c.execute("select dur from funds where name like '%Total Bond%'").fetchone()[0] is not None


def test_load_bulk_fixture_details(tmp_path):
    c = db(tmp_path)
    assert load_bulk(c, fixture_zip(tmp_path)) == 3
    vf = c.execute("select name, lei, net_assets, report_date, filed, form, accession, url, dur, ig from funds "
                   "where series_key='S000012762'").fetchone()
    assert vf[0] == "VANGUARD TARGET RETIREMENT 2050 FUND"                                      # name as filed
    assert vf[3] == "2026-06-30" and vf[4] == "2026-08-28" and vf[5] == "NPORT-P"               # REPORT_DATE, not the year end
    assert vf[6] == "0000752177-26-000400"
    assert vf[7] == "https://www.sec.gov/Archives/edgar/data/752177/000075217726000400/"        # registrant CIK, not the agent's
    assert vf[8] is None and vf[9] is None                                                      # no rate-risk data: unknown, not 0
    rows = c.execute("select n, name, lei, cusip, pct, value_usd from positions where series_key='S000012762' order by n").fetchall()
    assert [r[0] for r in rows] == list(range(1, 8))
    assert rows[0][1] == "Vanguard Total Bond Market II Index Fund" and rows[0][3] == "92203C105"
    assert rows[0][4] == pytest.approx(0.06618296158171) and rows[0][5] == pytest.approx(7155224207.98)
    assert count(c, "select count(*) from positions where series_key='S000002932'") == 40
    hkd = c.execute("select value_usd from positions where series_key='S000002932' and abs(pct - 2.3598146e-6) < 1e-15").fetchone()
    assert hkd[0] == pytest.approx(1524117.99)                                                  # CURRENCY_VALUE is already USD
    assert c.execute("select value from meta where key='bulk_loaded'").fetchone()[0] == "2026q3"
    assert count(c, "select count(*) from filings") == 3
    assert not list((tmp_path / "tmp").iterdir())                                                # extracted files are gone


def test_load_bulk_bond_metrics_use_the_summed_columns(tmp_path):
    c = db(tmp_path)
    load_bulk(c, fixture_zip(tmp_path))
    dv = read_tsv("INTEREST_RATE_RISK.tsv")
    total = abs(sum(float(dv[0][f"INTRST_RATE_CHANGE_{t}_DV01"]) for t in ("3MON", "1YR", "5YR", "10YR", "30YR")))
    info = [r for r in read_tsv("FUND_REPORTED_INFO.tsv") if r["SERIES_ID"] == "S000002564"][0]
    cs = lambda k: abs(sum(float(info[f"CREDIT_SPREAD_{t}_{k}"] or 0) for t in ("3MON", "1YR", "5YR", "10YR", "30YR")))
    dur, ig = c.execute("select dur, ig from funds where series_key='S000002564'").fetchone()
    assert dur == pytest.approx(total / float(info["NET_ASSETS"]) * 10000)
    assert ig == pytest.approx(cs("INVEST") / (cs("INVEST") + cs("NONINVEST")))


def test_load_bulk_without_registrant_file_still_loads(tmp_path):
    c = db(tmp_path)
    assert load_bulk(c, fixture_zip(tmp_path, with_registrant=False)) == 3
    assert c.execute("select url from funds where series_key='S000002564'").fetchone()[0].endswith("/000079410526000276/")


def test_series_less_filing_gets_cik_key(tmp_path):
    b = Bulk(tmp_path)
    b.filing("0001752724-26-000001", series_id="N/A", name="N/A", cik="0000884394")
    b.filing("0001752724-26-000002", series_id="", name="Nameless", cik="")           # no series and no CIK: skipped
    c = db(tmp_path)
    assert load_bulk(c, b.write()) == 1
    assert c.execute("select series_key, name from funds").fetchall() == [("C:884394", "Test Trust")]
    assert count(c, "select count(*) from filings") == 2                               # the skipped one is still recorded
    assert c.execute("select series_key from filings where accession='0001752724-26-000002'").fetchone()[0] is None


def test_identifiers_with_several_rows_never_duplicate_positions(tmp_path):
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", holdings=0)
    h1 = b.holding("0000000001-26-000001")
    h2 = b.holding("0000000001-26-000001")
    b.ident += [{"HOLDING_ID": h1, "IDENTIFIERS_ID": "2", "IDENTIFIER_ISIN": "US0378331005", "IDENTIFIER_TICKER": "AAPL"},
                {"HOLDING_ID": h1, "IDENTIFIERS_ID": "1", "IDENTIFIER_ISIN": "", "IDENTIFIER_TICKER": "AAPL.X"},
                {"HOLDING_ID": h1, "IDENTIFIERS_ID": "3", "IDENTIFIER_ISIN": "US0000000002", "IDENTIFIER_TICKER": "ZZZ"},
                {"HOLDING_ID": h2, "IDENTIFIERS_ID": "4", "IDENTIFIER_ISIN": "N/A", "IDENTIFIER_TICKER": ""}]
    c = db(tmp_path)
    load_bulk(c, b.write())
    rows = c.execute("select n, isin, ticker from positions order by n").fetchall()
    assert rows == [(1, "US0378331005", "AAPL.X"), (2, None, None)]                   # first non-empty of each, one row per holding


def test_all_zero_isin_is_none_and_never_masks_a_real_one(tmp_path):
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", holdings=0)
    h1, h2 = b.holding("0000000001-26-000001"), b.holding("0000000001-26-000001")
    b.ident += [{"HOLDING_ID": h1, "IDENTIFIERS_ID": "1", "IDENTIFIER_ISIN": "000000000000", "IDENTIFIER_TICKER": ""},
                {"HOLDING_ID": h1, "IDENTIFIERS_ID": "2", "IDENTIFIER_ISIN": "US0378331005", "IDENTIFIER_TICKER": ""},
                {"HOLDING_ID": h2, "IDENTIFIERS_ID": "3", "IDENTIFIER_ISIN": "000000000000", "IDENTIFIER_TICKER": ""}]
    c = db(tmp_path)
    load_bulk(c, b.write())
    assert c.execute("select isin from positions order by n").fetchall() == [("US0378331005",), (None,)]


def test_unknown_is_never_zero_and_negatives_kept(tmp_path):
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", holdings=0)
    b.holding("0000000001-26-000001", CURRENCY_VALUE="", PERCENTAGE="", ISSUER_CUSIP="000000000", ISSUER_LEI="00000000000000000000",
              ISSUER_TITLE="N/A", BALANCE="")
    b.holding("0000000001-26-000001", CURRENCY_VALUE="-500", PERCENTAGE="-0.5", OTHER_ASSET="Commodity", ASSET_CAT="OTHER",
              OTHER_ISSUER="Trust", ISSUER_TYPE="OTHER", DERIVATIVE_CAT="SWP")
    c = db(tmp_path)
    load_bulk(c, b.write())
    a, d = c.execute("select value_usd, pct, cusip, lei, title, balance, asset_cat, issuer_cat, deriv_cat from positions order by n").fetchall()
    assert a == (None, None, None, None, None, None, "EC", "CORP", None)
    assert d[0] == -500.0 and d[1] == pytest.approx(-0.005) and d[6] == "Commodity" and d[7] == "Trust" and d[8] == "SWP"


def test_bulk_keeps_a_coded_category_over_the_filers_words(tmp_path):
    # the free text only stands in for a code of OTHER: a fund holding coded RF stays RF
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", holdings=0)
    b.holding("0000000001-26-000001", ASSET_CAT="EC", OTHER_ASSET="Mutual fund shares", ISSUER_TYPE="RF",
              OTHER_ISSUER="Registered fund")
    c = db(tmp_path)
    load_bulk(c, b.write())
    assert c.execute("select asset_cat, issuer_cat from positions").fetchone() == ("EC", "RF")


def test_bulk_picks_the_latest_filing_per_series(tmp_path):
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", rd="30-JUN-2026", filed="28-AUG-2026", holdings=2)
    b.filing("0000000001-26-000002", rd="30-JUN-2026", filed="15-SEP-2026", form="NPORT-P/A", holdings=3)   # amendment wins
    b.filing("0000000001-26-000003", rd="31-MAY-2026", filed="30-SEP-2026", holdings=9)                      # older period, filed later
    c = db(tmp_path)
    assert load_bulk(c, b.write()) == 1
    assert c.execute("select accession, form, report_date from funds").fetchone() == ("0000000001-26-000002", "NPORT-P/A", "2026-06-30")
    assert count(c, "select count(*) from positions") == 3
    assert count(c, "select count(*) from filings") == 3


def test_bulk_never_replaces_with_something_not_newer(tmp_path):
    c = db(tmp_path)
    store.replace_fund(c, fund("S000000001", "2026-09-30", accession="keep"), [pos(i) for i in range(1, 5)])
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", rd="30-JUN-2026", holdings=2)
    assert load_bulk(c, b.write()) == 0
    assert c.execute("select accession from funds").fetchone()[0] == "keep"
    assert count(c, "select count(*) from positions") == 4


def test_bulk_amendment_with_no_holdings_does_not_wipe(tmp_path):
    c = db(tmp_path)
    store.replace_fund(c, fund("S000000001", "2026-06-30", accession="keep"), [pos(i) for i in range(1, 5)])
    b = Bulk(tmp_path)
    b.filing("0000000001-26-000001", rd="30-JUN-2026", form="NPORT-P/A", filed="15-SEP-2026", holdings=0)
    assert load_bulk(c, b.write()) == 0
    assert count(c, "select count(*) from positions") == 4 and c.execute("select accession from funds").fetchone()[0] == "keep"


def test_bulk_without_a_quarter_in_the_name_leaves_meta_alone(tmp_path):
    c = db(tmp_path)
    load_bulk(c, zip_dir(fixture_bulk(tmp_path), tmp_path / "b.zip"))
    assert store.get_meta(c, "bulk_loaded") is None and count(c, "select count(*) from funds") == 3


def test_bulk_zip_missing_a_table_changes_nothing(tmp_path):
    folder = fixture_bulk(tmp_path)
    (folder / "IDENTIFIERS.tsv").unlink()
    c = db(tmp_path)
    with pytest.raises(ValueError):
        load_bulk(c, zip_dir(folder, tmp_path / "2026q3_nport.zip"))
    assert count(c, "select count(*) from funds") == 0 and store.get_meta(c, "bulk_loaded") is None


# ---- bulk_due ----------------------------------------------------------

def test_bulk_due_next_quarter(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "bulk_loaded", "2026q3")
    seen = []
    monkeypatch.setattr(net, "head", lambda url: seen.append(url) or {})
    assert bulk_due(c) == "https://www.sec.gov/files/dera/data/form-n-port-data-sets/2026q4_nport.zip"
    assert seen == ["https://www.sec.gov/files/dera/data/form-n-port-data-sets/2026q4_nport.zip"]
    store.set_meta(c, "bulk_loaded", "2026q4")
    assert bulk_due(c).endswith("/2027q1_nport.zip")


def test_bulk_due_none_when_not_posted(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "bulk_loaded", "2026q3")
    monkeypatch.setattr(net, "head", lambda url: (_ for _ in ()).throw(net.FetchError(404, url)))
    assert bulk_due(c) is None


def test_bulk_due_other_errors_are_not_hidden(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "bulk_loaded", "2026q3")
    monkeypatch.setattr(net, "head", lambda url: (_ for _ in ()).throw(net.FetchError(503, url)))
    with pytest.raises(net.FetchError):
        bulk_due(c)


def test_bulk_due_cold_start_takes_the_latest_posted_quarter(tmp_path, monkeypatch):
    c = db(tmp_path)
    monkeypatch.setattr(holdings, "_today", lambda: date(2026, 12, 19))

    def head(url):
        if "2026q4" in url or "2026q3" not in url:
            raise net.FetchError(404, url)
        return {}
    monkeypatch.setattr(net, "head", head)
    assert bulk_due(c).endswith("/2026q3_nport.zip")


# ---- daily -------------------------------------------------------------

def test_failed_fetch_keeps_existing_and_retries(tmp_path, monkeypatch):   # Review Focus 3
    c = store.connect(str(tmp_path / "t.db"))
    store.replace_fund(c, fund("S000012762", "2026-06-30"), [pos(i) for i in range(7)])
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", cik="752177", acc="0000932471-26-000999")])
    monkeypatch.setattr(net, "get", lambda *a, **k: (_ for _ in ()).throw(net.FetchError(503, "x")))
    daily(c, date(2026, 12, 18))
    assert c.execute("select count(*) from positions where series_key='S000012762'").fetchone()[0] == 7
    assert c.execute("select count(*) from filings where accession='0000932471-26-000999'").fetchone()[0] == 0


def test_daily_amendment_replaces_through_the_real_path(tmp_path, monkeypatch):    # Review Focus 1
    c = db(tmp_path)
    store.replace_fund(c, fund("S000012762", "2026-09-30", filed="2026-11-20"), [pos(i) for i in range(1, 6)])
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P/A", "752177", "0000932471-26-001000"),
                                                        idx_row("8-K", "1", "0000000000-26-000001")])
    urls = []
    monkeypatch.setattr(net, "get", lambda url, **k: urls.append(url) or nport_xml(n=4))
    assert daily(c, date(2026, 12, 18)) == 1
    assert urls == ["https://www.sec.gov/Archives/edgar/data/752177/000093247126001000/primary_doc.xml"]
    assert count(c, "select count(*) from positions where series_key='S000012762'") == 4
    assert c.execute("select form, filed, accession from funds").fetchone() == ("NPORT-P/A", "2026-12-18", "0000932471-26-001000")
    assert count(c, "select count(*) from filings where accession='0000932471-26-001000'") == 1
    assert daily(c, date(2026, 12, 18)) == 0 and len(urls) == 1          # recorded: not fetched again


def test_daily_older_filing_is_recorded_and_ignored(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.replace_fund(c, fund("S000012762", "2026-09-30"), [pos(i) for i in range(1, 6)])
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "752177", "0000932471-26-001001")])
    monkeypatch.setattr(net, "get", lambda url, **k: nport_xml(rep_pd="2026-06-30", n=2))
    assert daily(c, date(2026, 12, 18)) == 0
    assert count(c, "select count(*) from positions") == 5
    assert count(c, "select count(*) from filings where accession='0000932471-26-001001'") == 1


def test_daily_filing_without_report_date_is_recorded_as_skipped(tmp_path, monkeypatch):
    c = db(tmp_path)
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "752177", "0000932471-26-001002")])
    monkeypatch.setattr(net, "get", lambda url, **k: nport_xml(rep_pd=None))
    assert daily(c, date(2026, 12, 18)) == 0
    assert count(c, "select count(*) from funds") == 0
    assert c.execute("select series_key, report_date from filings").fetchall() == [(None, None)]


def test_daily_one_bad_filing_does_not_stop_the_rest(tmp_path, monkeypatch):
    c = db(tmp_path)
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "1", "0000000001-26-000001"),
                                                        idx_row("NPORT-P", "2", "0000000002-26-000002")])
    monkeypatch.setattr(net, "get", lambda url, **k: b"<not xml" if "/1/" in url else nport_xml(series_id="S000000002"))
    assert daily(c, date(2026, 12, 18)) == 1
    assert count(c, "select count(*) from funds where series_key='S000000002'") == 1
    assert count(c, "select count(*) from filings where accession='0000000001-26-000001'") == 0     # retried next time


def test_daily_missing_primary_doc_is_recorded_not_retried(tmp_path, monkeypatch):
    c = db(tmp_path)
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "1", "0000000001-26-000001"),
                                                        idx_row("NPORT-P", "2", "0000000001-26-000001")])    # co-registrants
    tried = []
    monkeypatch.setattr(net, "get", lambda url, **k: tried.append(url) or (_ for _ in ()).throw(net.FetchError(404, url)))
    daily(c, date(2026, 12, 18))
    assert len(tried) == 2 and count(c, "select count(*) from filings") == 1


def test_daily_tries_the_next_cik_of_a_co_registered_filing(tmp_path, monkeypatch):
    c = db(tmp_path)
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "1", "0000000001-26-000001"),
                                                        idx_row("NPORT-P", "2", "0000000001-26-000001")])

    def get(url, **k):
        if "/data/1/" in url:
            raise net.FetchError(404, url)
        return nport_xml()
    monkeypatch.setattr(net, "get", get)
    assert daily(c, date(2026, 12, 18)) == 1
    assert c.execute("select url from funds").fetchone()[0].startswith("https://www.sec.gov/Archives/edgar/data/2/")


# ---- catch_up ----------------------------------------------------------

def test_catch_up_caps_at_ten_days_and_sets_daily_through(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "bulk_loaded", "2026q3")
    days = []
    monkeypatch.setattr(edgar, "form_idx", lambda day: days.append(day) or [])
    assert catch_up(c, date(2026, 12, 19)) == 0
    assert days[0] == date(2026, 10, 1) and len(days) == 10 and all(d.weekday() < 5 for d in days)
    assert store.get_meta(c, "daily_through") == "2026-10-14"
    days.clear()
    catch_up(c, date(2026, 12, 19))
    assert days[0] == date(2026, 10, 15) and store.get_meta(c, "daily_through") == "2026-10-28"


def test_catch_up_leaves_yesterday_for_the_next_run(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-12-16")
    days = []
    monkeypatch.setattr(edgar, "form_idx", lambda day: days.append(day) or [])
    catch_up(c, date(2026, 12, 19))
    assert days == [date(2026, 12, 17)] and store.get_meta(c, "daily_through") == "2026-12-17"   # not the 18th (yesterday)
    days.clear()
    catch_up(c, date(2026, 12, 20))
    assert days == [date(2026, 12, 18)]


def test_catch_up_stops_two_days_back_and_skips_weekends(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-12-17")
    days = []
    monkeypatch.setattr(edgar, "form_idx", lambda day: days.append(day) or [])
    catch_up(c, date(2026, 12, 21))                                   # Monday: two days back is Saturday
    assert days == [date(2026, 12, 18)] and store.get_meta(c, "daily_through") == "2026-12-19"
    days.clear()
    catch_up(c, date(2026, 12, 21))
    assert days == []


def test_catch_up_with_nothing_to_start_from_does_nothing(tmp_path, monkeypatch):
    c = db(tmp_path)
    monkeypatch.setattr(edgar, "form_idx", lambda day: pytest.fail("must not fetch"))
    assert catch_up(c, date(2026, 12, 19)) == 0 and store.get_meta(c, "daily_through") is None


def test_catch_up_retries_a_day_whose_fetch_failed(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-12-16")
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "752177", f"0000932471-26-0010{day.day}")]
                        if day == date(2026, 12, 17) else [])
    monkeypatch.setattr(net, "get", lambda *a, **k: (_ for _ in ()).throw(net.FetchError(503, "x")))
    assert catch_up(c, date(2026, 12, 19)) == 0
    assert store.get_meta(c, "daily_through") == "2026-12-17"           # moves on ...
    assert json.loads(store.get_meta(c, "daily_retry")) == {"2026-12-17": 1}   # ... but remembers the failed day
    monkeypatch.setattr(net, "get", lambda *a, **k: nport_xml())
    assert catch_up(c, date(2026, 12, 19)) == 1
    assert json.loads(store.get_meta(c, "daily_retry")) == {}
    assert count(c, "select count(*) from funds") == 1


def test_catch_up_gives_up_on_a_day_after_five_failures(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-12-18")
    store.set_meta(c, "daily_retry", json.dumps({"2026-12-17": 4}))
    monkeypatch.setattr(edgar, "form_idx", lambda day: [idx_row("NPORT-P", "1", "0000000001-26-000001")])
    monkeypatch.setattr(net, "get", lambda *a, **k: (_ for _ in ()).throw(net.FetchError(503, "x")))
    catch_up(c, date(2026, 12, 19))
    assert json.loads(store.get_meta(c, "daily_retry")) == {}


# ---- catch_up: days with no index ---------------------------------------

EMPTY_IDX = b"Description: Daily Index\n-----------------------------\n"


SEC_MISSING = (b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>NoSuchKey</Code><Message>The specified key does not '
               b'exist.</Message><Key>Archives/edgar/daily-index/2026/QTR4/form.20261012.idx</Key></Error>')
THROTTLE_PAGE = (b"<!DOCTYPE html>\n<html lang='en'><head><title>SEC.gov | Request Rate Threshold Exceeded</title></head>"
                 b"<body><h1>Your Request Originates from an Undeclared Automated Tool</h1>" + b"<p>...</p>" * 300 + b"</body></html>")


def index_stub(monkeypatch, missing, status=403, ctype="application/xml", body=SEC_MISSING):
    """net.get for daily indexes: the days in `missing` answer `status` (with that content type and body, by default
    the SEC's short missing-file reply), every other day an empty index."""
    asked = []

    def get(url, **k):
        if "/daily-index/" not in url:
            raise AssertionError(f"unexpected fetch {url}")
        ymd = url.rsplit("form.", 1)[1][:8]
        day = date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:]))
        asked.append(day)
        if day in missing:
            raise net.FetchError(status, url, ctype, None if body is None else body[:4096])
        return EMPTY_IDX
    monkeypatch.setattr(net, "get", get)
    return asked


def test_catch_up_skips_a_holiday_index_and_continues(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    asked = index_stub(monkeypatch, {date(2026, 10, 12)})          # Columbus Day: the SEC answers 403
    assert catch_up(c, date(2026, 10, 16)) == 0
    assert asked == [date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)]
    assert store.get_meta(c, "daily_through") == "2026-10-14"
    assert json.loads(store.get_meta(c, "daily_retry")) == {}


def test_catch_up_404_day_is_also_skipped(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12)}, status=404)
    catch_up(c, date(2026, 10, 16))
    assert store.get_meta(c, "daily_through") == "2026-10-14"


def test_catch_up_three_missing_weekdays_in_a_row_is_an_outage(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)})
    with pytest.raises(edgar.IndexOutage):
        catch_up(c, date(2026, 10, 16))
    # the missed days are read again next run (from the day before the first of them)
    assert store.get_meta(c, "daily_through") == "2026-10-11"


def test_catch_up_outage_marks_the_step_failed(tmp_path, monkeypatch):
    from pipeline import build
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)})
    run = build.Run(c, date(2026, 10, 16))
    run.guard("catch_up", catch_up, c, date(2026, 10, 16))
    assert run.failed == {"sec_nport"}


def test_catch_up_counts_misses_across_runs(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)})
    catch_up(c, date(2026, 10, 14))                                  # reads the 12th
    catch_up(c, date(2026, 10, 15))                                  # reads the 13th
    with pytest.raises(edgar.IndexOutage):
        catch_up(c, date(2026, 10, 16))                              # the 14th: the third in a row
    assert store.get_meta(c, "daily_through") == "2026-10-11"


def test_catch_up_a_later_index_clears_a_run_of_closures(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2025-12-23")
    # three weekday closures in a row (a holiday with extra closing days around it); the next Monday has an index
    index_stub(monkeypatch, {date(2025, 12, 24), date(2025, 12, 25), date(2025, 12, 26)})
    catch_up(c, date(2025, 12, 31))
    assert store.get_meta(c, "daily_through") == "2025-12-29"
    assert json.loads(store.get_meta(c, "daily_misses") or "[]") == []


def test_catch_up_any_other_status_still_fails(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12)}, status=401)
    with pytest.raises(net.FetchError):
        catch_up(c, date(2026, 10, 16))
    assert store.get_meta(c, "daily_through") == "2026-10-11"          # the weekend, not the failed Monday


# ---- a throttle page is not a holiday; skipped days are looked at once more ----------------

def test_catch_up_html_403_stops_without_advancing(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 13)}, ctype="text/html", body=THROTTLE_PAGE)
    with pytest.raises(net.FetchError):
        catch_up(c, date(2026, 10, 16))
    assert store.get_meta(c, "daily_through") == "2026-10-12"          # the 12th was read; the 13th will be tried again
    assert json.loads(store.get_meta(c, "daily_recheck") or "[]") == []


def test_catch_up_html_403_marks_the_step_failed(tmp_path, monkeypatch):
    from pipeline import build
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12)}, ctype="text/html", body=THROTTLE_PAGE)
    run = build.Run(c, date(2026, 10, 16))
    run.guard("catch_up", catch_up, c, date(2026, 10, 16))
    assert run.failed == {"sec_nport"} and store.get_meta(c, "daily_through") == "2026-10-11"     # not past the 12th


def test_catch_up_skipped_day_is_rechecked_next_run_and_read_when_it_exists(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    monkeypatch.setattr(edgar, "form_idx", lambda day: edgar.NoIndex() if day == date(2026, 10, 12) else [])
    catch_up(c, date(2026, 10, 14))                                    # reads the 12th: no index
    assert json.loads(store.get_meta(c, "daily_recheck")) == ["2026-10-12"]
    asked = []

    def late(day):                                                     # the 12th's index has appeared since
        asked.append(day)
        return [idx_row("NPORT-P", "752177", "0000932471-26-000999")] if day == date(2026, 10, 12) else []
    monkeypatch.setattr(edgar, "form_idx", late)
    monkeypatch.setattr(net, "get", lambda url, **k: nport_xml())
    assert catch_up(c, date(2026, 10, 15)) == 1
    assert asked == [date(2026, 10, 12), date(2026, 10, 13)]
    assert count(c, "select count(*) from funds") == 1
    assert json.loads(store.get_meta(c, "daily_recheck")) == []


def test_catch_up_recheck_still_missing_is_dropped(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    asked = index_stub(monkeypatch, {date(2026, 10, 12)})
    catch_up(c, date(2026, 10, 14))
    catch_up(c, date(2026, 10, 15))                                    # the 12th once more, then the 13th
    catch_up(c, date(2026, 10, 16))                                    # the 14th only
    assert asked == [date(2026, 10, 12), date(2026, 10, 12), date(2026, 10, 13), date(2026, 10, 14)]
    assert json.loads(store.get_meta(c, "daily_recheck")) == []


def test_catch_up_rechecked_day_with_an_index_no_longer_counts_toward_an_outage(tmp_path, monkeypatch):
    c = db(tmp_path)
    store.set_meta(c, "daily_through", "2026-10-09")
    index_stub(monkeypatch, {date(2026, 10, 12), date(2026, 10, 13)})
    catch_up(c, date(2026, 10, 15))                                    # the 12th and 13th: no index
    index_stub(monkeypatch, {date(2026, 10, 13), date(2026, 10, 14)})  # the 12th's index turns up late
    catch_up(c, date(2026, 10, 16))                                    # no outage: the run of misses is the 13th, 14th
    assert json.loads(store.get_meta(c, "daily_misses")) == ["2026-10-13", "2026-10-14"]
    assert store.get_meta(c, "daily_through") == "2026-10-14"
