"""Capture real, trimmed data samples into tests/fixtures/. Run on a local machine.

    SEC_USER_AGENT='<tool name> <contact>' .venv/bin/python scripts/capture_fixtures.py [step ...]

Steps are independent; a failed step is reported and the rest still run.
Fixtures are real data, trimmed, each under 2 MB. Never invents data.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from pipeline import net  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
MAX_BYTES = 2_000_000
# Big downloads (the 462 MB N-PORT zip, the risk/return zips) and their extracted
# members live here, outside the repo. Set CAPTURE_WORK to reuse a folder; delete it after.
WORK = Path(os.environ.get("CAPTURE_WORK") or tempfile.mkdtemp(prefix="fund-library-capture-"))
SEC = "https://www.sec.gov"

SERIES = {  # ticker -> (series id, class id), from company_tickers_mf.json
    "VFIFX": ("S000012762", "C000034441"), "VXUS": ("S000002932", "C000094038"),
    "BND": ("S000002564", "C000046844"), "AIS": ("S000087829", "C000253837"),
    "FXAIX": ("S000006027", "C000100045"), "VTSAX": ("S000002848", "C000007806"),
    "VTI": ("S000002848", "C000007808"), "AGTHX": ("S000009228", "C000025064"),
    "VADAX": ("S000027817", "C000084406"), "GFIRX": ("S000034856", "C000107197"),
}
RR_FUNDS = ["AIS", "FXAIX", "VTSAX", "VTI", "AGTHX", "VADAX", "GFIRX"]


def _write(name: str, obj) -> None:
    FIX.mkdir(parents=True, exist_ok=True)
    path = FIX / name
    path.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    size = path.stat().st_size
    assert size < MAX_BYTES, f"{name} is {size} bytes"
    print(f"  wrote {name} ({size:,} bytes)")


def tickerinside() -> None:
    """Real TickerInside fund files; holdings cut to 25 (kept whole when a file has 200 or fewer), weekly series cut to 8."""
    for ticker in ("ARTY", "VTI"):
        d = net.get_json(f"https://tickerinside.com/api/v1/fund/{ticker}.json")
        if len(d["holdings"]) > 200:
            d["holdings"] = dict(list(d["holdings"].items())[:25])
        d["weekly"] = d["weekly"][:8]
        _write(f"tickerinside_{ticker.lower()}.json", d)


def openfigi() -> None:
    jobs = [{"idType": "ID_ISIN", "idValue": "US0378331005"},      # Apple
            {"idType": "ID_ISIN", "idValue": "US02079K3059"}]      # Alphabet class A
    _write("openfigi_aapl_googl.json", net.post_json("https://api.openfigi.com/v3/mapping", jobs))


def gleif() -> None:
    _write("gleif_apple.json", net.get_json("https://api.gleif.org/api/v1/lei-records/HWUPKR0MPOU8FGXBT394"))


def wikidata() -> None:
    q = ('SELECT ?c ?cLabel ?ind ?indLabel WHERE { ?c wdt:P946 "JP3633400001"; wdt:P452 ?ind . '
         'SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }')
    url = "https://query.wikidata.org/sparql?format=json&query=" + urllib.parse.quote(q)
    _write("wikidata_toyota.json", net.get_json(url))


# ---- SEC steps (need SEC_USER_AGENT: tool name + contact email) ----

def _write_text(name: str, text: str) -> None:
    path = FIX / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    assert path.stat().st_size < MAX_BYTES, f"{name} is {path.stat().st_size} bytes"
    print(f"  wrote {name} ({path.stat().st_size:,} bytes)")


def _download(url: str, dest: Path) -> Path:
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        print(f"  downloading {url}")
        dest.write_bytes(net.get(url, timeout=3600))
    return dest


def _subset_tickers(name: str, url: str, keep: set[str], symbol_col: str) -> None:
    d = net.get_json(url)
    cols = d["fields"]
    i = cols.index(symbol_col)
    rows = [r for r in d["data"] if str(r[i]).upper() in keep]
    found = {str(r[i]).upper() for r in rows}
    dupes = len(rows) - len(found)
    print(f"  {name}: kept {len(rows)} rows; missing {sorted(keep - found) or 'none'}; repeated symbols {dupes}")
    _write(name, {"fields": cols, "data": rows})


def tickers() -> None:
    mf = set(SERIES) | {"SPAXX", "VMFXX"}
    d = net.get_json(f"{SEC}/files/company_tickers_mf.json")
    i = d["fields"].index("symbol")
    seen: dict[str, list] = {}
    for r in d["data"]:
        seen.setdefault(str(r[i]).upper(), []).append(r)
    rows = [r for k in sorted(mf) for r in seen.get(k, [])]
    # Rows that share one symbol (none exist in today's file; the test for them builds its own).
    shared = [r for k, v in seen.items() if len(v) > 1 for r in v][:2]
    print(f"  company_tickers_mf: symbols shared by two rows in the live file: {len({r[i] for r in shared}) if shared else 'none'}")
    _write("company_tickers_mf.json", {"fields": d["fields"], "data": rows + shared})
    names = {"SPY", "DIA", "GLD", "IBIT", "AAPL", "GOOG", "GOOGL"}
    c = net.get_json(f"{SEC}/files/company_tickers.json")
    rows = {k: v for k, v in c.items() if v["ticker"].upper() in names}
    print(f"  company_tickers: kept {len(rows)}; missing {sorted(names - {v['ticker'] for v in rows.values()}) or 'none'}")
    _write("company_tickers.json", rows)
    _subset_tickers("company_tickers_exchange.json", f"{SEC}/files/company_tickers_exchange.json", names, "ticker")


def _latest_nport_xml(series_id: str) -> tuple[str, str]:
    """(accession folder URL, xml text) of the series' latest NPORT-P whose primary_doc is that series."""
    feed = net.get(f"{SEC}/cgi-bin/browse-edgar?action=getcompany&CIK={series_id}&type=NPORT-P&count=10&output=atom").decode()
    cik = str(int(re.search(r"<cik>(\d+)</cik>", feed).group(1)))
    for acc in re.findall(r"<accession-number>([^<]+)</accession-number>", feed):
        base = f"{SEC}/Archives/edgar/data/{cik}/{acc.replace('-', '')}"
        xml = net.get(f"{base}/primary_doc.xml", timeout=600).decode("utf-8")
        if f"<seriesId>{series_id}</seriesId>" in xml and "<submissionType>NPORT-P</submissionType>" in xml:
            print(f"  {series_id}: accession {acc}, {len(xml):,} bytes before trimming")
            return base, xml
    raise RuntimeError(f"no NPORT-P found for {series_id}")


def _keep_first_holdings(xml: str, n: int) -> str:
    start = xml.index("<invstOrSecs>")
    end = xml.index("</invstOrSecs>")
    pos, found = start, 0
    while found < n:
        j = xml.find("</invstOrSec>", pos)
        if j < 0 or j >= end:
            break
        pos, found = j + len("</invstOrSec>"), found + 1
    return xml[:pos] + "\n  " + xml[end:]


def nport_xml() -> None:
    _, xml = _latest_nport_xml(SERIES["VFIFX"][0])
    _write_text("nport_vfifx.xml", xml)
    _, xml = _latest_nport_xml(SERIES["BND"][0])
    _write_text("nport_bond_sample.xml", _keep_first_holdings(xml, 25))
    _, xml = _latest_nport_xml(SERIES["VXUS"][0])
    _write_text("nport_vxus_head.xml", _keep_first_holdings(xml, 40))


def _tsv_reader(path: Path) -> str:
    return (f"read_csv('{path}', delim='\t', quote='', header=true, all_varchar=true, "
            "strict_mode=false, null_padding=true)")


def _write_tsv(path: Path, cols: list[str], rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["\t".join(cols)] + ["\t".join("" if v is None else str(v) for v in r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert path.stat().st_size < MAX_BYTES, f"{path} too big"
    print(f"  wrote {path.relative_to(FIX)} ({path.stat().st_size:,} bytes, {len(rows)} rows)")


def bulk() -> None:
    import duckdb
    zpath = _download(f"{SEC}/files/dera/data/form-n-port-data-sets/2026q3_nport.zip", WORK / "bulk" / "2026q3_nport.zip")
    x = WORK / "bulk" / "x"
    names = ["SUBMISSION", "FUND_REPORTED_INFO", "FUND_REPORTED_HOLDING", "IDENTIFIERS", "INTEREST_RATE_RISK"]
    with zipfile.ZipFile(zpath) as z:
        for n in names:
            if not (x / f"{n}.tsv").exists():
                z.extract(f"{n}.tsv", x)
    con = duckdb.connect()
    sids = ",".join(f"'{SERIES[t][0]}'" for t in ("VFIFX", "VXUS", "BND"))
    q = lambda n: _tsv_reader(x / f"{n}.tsv")  # noqa: E731
    accs = [r[0] for r in con.execute(f"select distinct ACCESSION_NUMBER from {q('FUND_REPORTED_INFO')} where SERIES_ID in ({sids})").fetchall()]
    print(f"  accessions in the 2026q3 bulk file for VFIFX/VXUS/BND: {len(accs)}")
    al = ",".join(f"'{a}'" for a in accs)
    out = FIX / "bulk"

    def dump(name: str, sql: str) -> None:
        cur = con.execute(sql)
        _write_tsv(out / f"{name}.tsv", [d[0] for d in cur.description], cur.fetchall())

    dump("SUBMISSION", f"select * from {q('SUBMISSION')} where ACCESSION_NUMBER in ({al}) order by 1")
    dump("FUND_REPORTED_INFO", f"select * from {q('FUND_REPORTED_INFO')} where ACCESSION_NUMBER in ({al}) and SERIES_ID in ({sids}) order by 1")
    dump("INTEREST_RATE_RISK", f"select * from {q('INTEREST_RATE_RISK')} where ACCESSION_NUMBER in ({al}) order by 1")
    con.execute(f"create temp table h as select * from (select *, row_number() over (partition by ACCESSION_NUMBER order by HOLDING_ID) rn "
                f"from {q('FUND_REPORTED_HOLDING')} where ACCESSION_NUMBER in ({al})) where rn <= 40")
    dump("FUND_REPORTED_HOLDING", "select * exclude (rn) from h order by ACCESSION_NUMBER, HOLDING_ID")
    dump("IDENTIFIERS", f"select i.* from {q('IDENTIFIERS')} i where i.HOLDING_ID in (select HOLDING_ID from h) order by HOLDING_ID, IDENTIFIERS_ID")
    pdf = net.get(f"{SEC}/files/nport_readme.pdf", timeout=300)
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs" / "nport_readme.pdf").write_bytes(pdf)
    print(f"  wrote docs/nport_readme.pdf ({len(pdf):,} bytes)")


RR_ZIPS = ["2026-11", "2026-10", "2026q3", "2026q2", "2026q1", "2025q4", "2025q3", "2025q2", "2025q1"]


def _rr_dir(name: str) -> Path:
    d = WORK / "rr" / f"x_{name}_rr1"
    if not d.exists():
        z = _download(f"{SEC}/files/dera/data/mutual-fund-prospectus-risk/return-summary-data-sets/{name}_rr1.zip", WORK / "rr" / f"{name}_rr1.zip")
        with zipfile.ZipFile(z) as zf:
            for m in ("sub", "num", "txt", "scn", "tag"):
                zf.extract(f"{m}.tsv", d)
    return d


def rr() -> None:
    """The latest filing that carries each fund's class-level ExpensesOverAssets, from whichever zip holds it."""
    import duckdb
    con = duckdb.connect()
    picks: dict[str, tuple[str, str, str, str]] = {}  # ticker -> (zip name, adsh, series, class)
    for name in RR_ZIPS:
        todo = [t for t in RR_FUNDS if t not in picks]
        if not todo:
            break
        d = _rr_dir(name)
        for t in todo:
            sid, cid = SERIES[t]
            r = con.execute(
                f"select s.adsh, s.filed, s.form from {_tsv_reader(d / 'num.tsv')} n join {_tsv_reader(d / 'sub.tsv')} s using (adsh) "
                f"where n.series = '{sid}' and n.class = '{cid}' and n.tag = 'ExpensesOverAssets' order by s.filed desc, s.adsh limit 1").fetchone()
            if r:
                picks[t] = (name, r[0], sid, cid)
                print(f"  {t}: {r[2]} filed {r[1]} in {name}, adsh {r[0]}")
    missing = [t for t in RR_FUNDS if t not in picks]
    if missing:
        print(f"  NOT FOUND in any zip: {missing}")
    cols: dict[str, tuple[list[str], list]] = {}
    tags: set[tuple[str, str]] = set()
    for t, (name, adsh, sid, cid) in picks.items():
        d = _rr_dir(name)
        for f, where in (
            ("sub", f"adsh = '{adsh}'"),
            ("num", f"adsh = '{adsh}' and series = '{sid}' and class in ('{cid}', '')"),
            ("txt", f"adsh = '{adsh}' and series = '{sid}' and class in ('{cid}', '') and length(value) <= 3000"),
            ("scn", f"adsh = '{adsh}' and seriesid = '{sid}' and classid = '{cid}'"),
        ):
            cur = con.execute(f"select * from {_tsv_reader(d / (f + '.tsv'))} where {where}")
            names = [x[0] for x in cur.description]
            rows = cur.fetchall()
            have = cols.setdefault(f, (names, []))[1]
            have.extend(r for r in rows if r not in have)
            if f in ("num", "txt"):
                ti, vi = names.index("tag"), names.index("version")
                tags.update((r[ti], r[vi]) for r in rows)
    # tag.tsv rows for the tags used, from the newest zip that defines each
    tag_rows: dict[tuple[str, str], list] = {}
    tag_cols: list[str] = []
    for name in {p[0] for p in picks.values()}:
        cur = con.execute(f"select * from {_tsv_reader(_rr_dir(name) / 'tag.tsv')}")
        tag_cols = [x[0] for x in cur.description]
        for r in cur.fetchall():
            if (r[0], r[1]) in tags:
                tag_rows.setdefault((r[0], r[1]), r)
    for f, (names, rows) in cols.items():
        _write_tsv(FIX / "rr" / f"{f}.tsv", names, sorted(rows, key=lambda r: tuple(str(v) for v in r[:3])))
    _write_tsv(FIX / "rr" / "tag.tsv", tag_cols, sorted(tag_rows.values()))
    if missing:
        raise RuntimeError(f"risk/return rows missing for {missing}")


FEE_SKIP = re.compile(r"(TextBlock|Heading|Caption|Label|AnnlRtr|Narrative|Return|Performance|Risk|Strategy|Objective)")


def xbrl() -> None:
    """FXAIX's 485BPOS instance filed 2026-04-24: only the contexts for the fund's class and series, and fee facts."""
    sid, cid = SERIES["FXAIX"]
    d = _rr_dir("2026q2")
    adsh = "0000819118-26-000072"
    inst = None
    for line in (d / "sub.tsv").read_text(encoding="utf-8").splitlines():
        c = line.split("\t")
        if c[0] == adsh:
            inst = c[27]
    assert inst, "FXAIX filing not found in 2026q2 sub.tsv"
    xml = net.get(f"{SEC}/Archives/edgar/data/819118/{adsh.replace('-', '')}/{inst}", timeout=300).decode("utf-8")
    keep_ctx = re.compile(rf"^Pid_{sid}_(contentCd_[A-Z0-9-]+|Cid_{cid})$")
    head = xml[: xml.index("<context ")]
    ctxs = [m for m in re.finditer(r'<context id="([^"]+)">.*?</context>', xml, re.S) if keep_ctx.match(m.group(1))]
    kept = {m.group(1) for m in ctxs}
    units = re.findall(r"<unit id=.*?</unit>", xml, re.S)
    facts = []
    for m in re.finditer(r'<oef:(\w+)\s[^>]*?contextRef="([^"]+)"[^>]*?(?:/>|>.*?</oef:\1>)', xml, re.S):
        if m.group(2) in kept and not FEE_SKIP.search(m.group(1)):
            facts.append(m.group(0))
    body = "\n    ".join([m.group(0) for m in ctxs] + units + facts)
    _write_text("fxaix_instance.xml", f"{head}{body}\n</xbrl>\n")


COMPANYFACTS_TAGS = {
    "us-gaap": ["EarningsPerShareDiluted", "EarningsPerShareBasic", "Revenues",
                "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet", "StockholdersEquity",
                "NetCashProvidedByUsedInOperatingActivities", "CommonStockDividendsPerShareDeclared",
                "CommonStockDividendsPerShareCashPaid"],
    "dei": ["EntityCommonStockSharesOutstanding"],
}


def companyfacts() -> None:
    d = net.get_json("https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json", timeout=300)
    d["facts"] = {ns: {t: v for t, v in d["facts"].get(ns, {}).items() if t in tags}
                  for ns, tags in COMPANYFACTS_TAGS.items()}
    _write("companyfacts_aapl.json", d)


def daily_index() -> None:
    """One real form.YYYYMMDD.idx, 30 lines, with NPORT-P and NPORT-P/A rows."""
    import datetime
    day = datetime.date(2026, 12, 18)
    for _ in range(40):
        if day.weekday() < 5:
            url = f"{SEC}/Archives/edgar/daily-index/{day.year}/QTR{(day.month - 1) // 3 + 1}/form.{day:%Y%m%d}.idx"
            try:
                text = net.get(url).decode("latin-1")
            except net.FetchError:
                text = ""
            lines = text.splitlines()
            amend = [ln for ln in lines if ln.startswith("NPORT-P/A")]
            plain = [ln for ln in lines if ln.startswith("NPORT-P ")]
            if amend and plain:
                head = lines[:11]
                other = [ln for ln in lines[11:] if not ln.startswith("NPORT-P")]
                rows = plain[:12] + amend[:3] + other[: 30 - len(head) - len(plain[:12]) - len(amend[:3])]
                print(f"  using {url.rsplit('/', 1)[1]}")
                _write_text("daily_form_idx.txt", "\n".join(head + rows[: 30 - len(head)]) + "\n")
                return
        day -= datetime.timedelta(days=1)
    raise RuntimeError("no recent day with both NPORT-P and NPORT-P/A rows")


STEPS = {"tickerinside": tickerinside, "openfigi": openfigi, "gleif": gleif, "wikidata": wikidata,
         "tickers": tickers, "nport_xml": nport_xml, "bulk": bulk, "rr": rr, "xbrl": xbrl,
         "companyfacts": companyfacts, "daily_index": daily_index}


def main(argv: list[str]) -> int:
    failed = []
    for name in argv or STEPS:
        print(name)
        try:
            STEPS[name]()
        except Exception as e:
            failed.append(name)
            print(f"  FAILED: {type(e).__name__}: {e}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
