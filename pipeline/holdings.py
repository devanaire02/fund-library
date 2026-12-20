"""Every fund's latest full holdings list: the SEC's quarterly bulk set, then daily new N-PORT filings.

Rules that matter:
- A fund is only ever replaced by a filing that `is_newer` (a later period, an amendment of the same
  period, or a later filing of the same kind). `store.replace_fund` additionally refuses to empty a fund.
- A failed fetch records nothing, so the filing is tried again; `catch_up` remembers days that had failures.
- Unknown is never zero: empty, "N/A" and all-zero identifiers become None, as in `pipeline.nport`.
"""
from __future__ import annotations

import calendar
import itertools
import json
import logging
import re
import shutil
import tempfile
import zipfile
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import duckdb

from pipeline import edgar, net, nport, store

log = logging.getLogger(__name__)

BULK_URL = "https://www.sec.gov/files/dera/data/form-n-port-data-sets/{q}_nport.zip"
FILING_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/primary_doc.xml"
FORMS = ("NPORT-P", "NPORT-P/A")
AMENDMENT = "NPORT-P/A"
LAG_DAYS = 2           # catch_up stops two days back: see catch_up
MAX_DAYS = 10          # weekdays of daily filings read in one run
MAX_RETRIES = 5        # runs a failed day is retried before it is left to the next quarterly bulk set
COLD_START_QUARTERS = 4

REQUIRED = ("SUBMISSION", "FUND_REPORTED_INFO", "FUND_REPORTED_HOLDING", "IDENTIFIERS", "INTEREST_RATE_RISK")
OPTIONAL = ("REGISTRANT",)   # the only table that carries the registrant's CIK
_NA = {"", "N/A", "NA", "NONE"}
_ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_QUARTER = re.compile(r"(\d{4})q([1-4])", re.I)
_DV01 = [f"INTRST_RATE_CHANGE_{t}_DV01" for t in ("3MON", "1YR", "5YR", "10YR", "30YR")]
_CS_IG = [f"CREDIT_SPREAD_{t}_INVEST" for t in ("3MON", "1YR", "5YR", "10YR", "30YR")]
_CS_HY = [f"CREDIT_SPREAD_{t}_NONINVEST" for t in ("3MON", "1YR", "5YR", "10YR", "30YR")]


def _today() -> date:
    return date.today()


# ---- ordering ----------------------------------------------------------

def is_newer(existing: dict | None, incoming: dict) -> bool:
    """True when `incoming` should replace `existing`.

    A later period wins; within a period an amendment (NPORT-P/A) replaces an original, and of two filings of
    the same kind the later-filed one wins (so an older amendment never replaces a newer one).
    """
    if not existing:
        return True
    new, old = incoming.get("report_date"), existing.get("report_date")
    if not new:
        return False
    if not old or new > old:
        return True
    if new < old:
        return False
    new_amend, old_amend = incoming.get("form") == AMENDMENT, existing.get("form") == AMENDMENT
    if new_amend != old_amend:
        return new_amend
    return (incoming.get("filed") or "") > (existing.get("filed") or "")


def _stored(conn, series_key: str) -> dict | None:
    row = conn.execute("SELECT report_date, filed, form FROM funds WHERE series_key = ?", (series_key,)).fetchone()
    return {"report_date": row[0], "filed": row[1], "form": row[2]} if row else None


# ---- small helpers -----------------------------------------------------

def _clean(v) -> str | None:
    if v is None:
        return None
    v = str(v).strip()
    return None if v.upper() in _NA else v


def _ident(v) -> str | None:
    v = _clean(v)
    return None if v is None or not v.strip("0") else v


def _num(v) -> float | None:
    v = _clean(v)
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _quarter_end(q: str) -> date:
    y, n = int(q[:4]), int(q[5])
    return date(y, n * 3, calendar.monthrange(y, n * 3)[1])


def _next_quarter(y: int, n: int) -> tuple[int, int]:
    return (y + 1, 1) if n == 4 else (y, n + 1)


def _sql_str(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


_MONTHS = "['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC']"


def _iso_sql(col: str) -> str:
    """SQL turning `28-SEP-2026` (or an ISO date) into `2026-09-28`; NULL when it is neither."""
    c = f"trim({col})"
    return (f"CASE WHEN regexp_matches({c}, '^\\d{{4}}-\\d{{2}}-\\d{{2}}') THEN substr({c}, 1, 10) "
            f"WHEN regexp_matches({c}, '^\\d{{1,2}}-[A-Za-z]{{3}}-\\d{{4}}$') THEN "
            f"split_part({c}, '-', 3) || '-' || lpad(CAST(list_position({_MONTHS}, upper(split_part({c}, '-', 2))) AS VARCHAR), 2, '0')"
            f" || '-' || lpad(split_part({c}, '-', 1), 2, '0') END")


def _abs_sum_sql(cols: list[str]) -> str:
    """|sum| of the columns that have a value in this row; NULL when none do."""
    vals = [f"TRY_CAST({c} AS DOUBLE)" for c in cols]
    none = " AND ".join(f"{v} IS NULL" for v in vals)
    return f"CASE WHEN {none} THEN NULL ELSE abs({' + '.join(f'coalesce({v}, 0)' for v in vals)}) END"


def _tmp_root(conn) -> Path:
    for _, name, path in conn.execute("PRAGMA database_list").fetchall():
        if name == "main" and path:
            return Path(path).parent / "tmp"
    return Path("state/tmp")


def _record(conn, rows: list[tuple]) -> None:
    conn.executemany("INSERT OR REPLACE INTO filings(accession, series_key, cik, report_date, filed, form) VALUES (?, ?, ?, ?, ?, ?)", rows)


def _filing_url(cik, accession: str) -> str:
    return FILING_URL.replace("primary_doc.xml", "").format(cik=int(cik), acc=re.sub(r"[^0-9A-Za-z]", "", accession))


# ---- quarterly bulk set ------------------------------------------------

def _extract(zip_path: Path, folder: Path) -> dict[str, Path]:
    """Write the wanted tables from the zip into `folder`, one at a time (the zip is several hundred MB)."""
    wanted = {n.upper() for n in REQUIRED + OPTIONAL}
    out: dict[str, Path] = {}
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            p = Path(info.filename)
            stem = p.stem.upper()
            if info.is_dir() or p.suffix.lower() != ".tsv" or stem not in wanted or stem in out:
                continue
            dest = folder / f"{stem}.tsv"
            with z.open(info) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)
            out[stem] = dest
    missing = [n for n in REQUIRED if n not in out]
    if missing:
        raise ValueError(f"bulk zip is missing {missing}")
    return out


def _csv(path: Path) -> str:
    return (f"read_csv({_sql_str(path)}, delim='\t', header=true, all_varchar=true, quote='', escape='', "
            f"strict_mode=false, null_padding=true, ignore_errors=true)")


def _build_tables(con, files: dict[str, Path]) -> None:
    """Load the tables into a scratch DuckDB and pick, per series key, the filing that should win."""
    reg = (f"SELECT ACCESSION_NUMBER acc, min(try_cast(CIK AS BIGINT)) cik, min(REGISTRANT_NAME) reg_name FROM {_csv(files['REGISTRANT'])} "
           f"GROUP BY 1") if "REGISTRANT" in files else "SELECT NULL::VARCHAR acc, NULL::BIGINT cik, NULL::VARCHAR reg_name WHERE false"
    con.execute(f"CREATE TABLE reg AS {reg}")
    con.execute(f"""CREATE TABLE sub AS SELECT ACCESSION_NUMBER acc, upper(trim(SUB_TYPE)) form,
        {_iso_sql('FILING_DATE')} filed, {_iso_sql('REPORT_DATE')} rd FROM {_csv(files['SUBMISSION'])}""")
    con.execute(f"""CREATE TABLE dv AS SELECT ACCESSION_NUMBER acc, CASE WHEN count(*) FILTER (WHERE {" OR ".join(f'{c} IS NOT NULL' for c in _DV01)}) = 0
        THEN NULL ELSE abs({' + '.join(f"coalesce(sum(TRY_CAST({c} AS DOUBLE)), 0)" for c in _DV01)}) END dv01
        FROM {_csv(files['INTEREST_RATE_RISK'])} GROUP BY 1""")
    con.execute(f"""CREATE TABLE info AS SELECT ACCESSION_NUMBER acc, SERIES_NAME, SERIES_ID, SERIES_LEI, TRY_CAST(NET_ASSETS AS DOUBLE) na,
        {_abs_sum_sql(_CS_IG)} cs_ig, {_abs_sum_sql(_CS_HY)} cs_hy FROM {_csv(files['FUND_REPORTED_INFO'])}""")
    # one row per accession, with the series key (C:{cik} when the filer files "N/A")
    con.execute("""CREATE TABLE cand AS SELECT s.acc, s.form, s.filed, s.rd, i.SERIES_NAME, i.SERIES_LEI, i.na, i.cs_ig, i.cs_hy, d.dv01,
        r.cik, r.reg_name,
        CASE WHEN i.acc IS NULL THEN NULL
             WHEN i.SERIES_ID IS NULL OR upper(trim(i.SERIES_ID)) IN ('', 'N/A', 'NA', 'NONE')
                  THEN CASE WHEN r.cik IS NOT NULL THEN 'C:' || CAST(r.cik AS VARCHAR) END
             ELSE trim(i.SERIES_ID) END sk
        FROM sub s LEFT JOIN info i ON i.acc = s.acc LEFT JOIN reg r ON r.acc = s.acc LEFT JOIN dv d ON d.acc = s.acc""")
    con.execute("""CREATE TABLE picked AS SELECT * EXCLUDE rn FROM (SELECT *, row_number() OVER (PARTITION BY sk
        ORDER BY rd DESC, (form = 'NPORT-P/A') DESC, filed DESC NULLS LAST, acc DESC) rn FROM cand WHERE sk IS NOT NULL AND rd IS NOT NULL)
        WHERE rn = 1""")
    con.execute(f"""CREATE TABLE ident AS SELECT HOLDING_ID hid,
        arg_min(IDENTIFIER_ISIN, try_cast(IDENTIFIERS_ID AS BIGINT)) FILTER (WHERE upper(trim(coalesce(IDENTIFIER_ISIN, ''))) NOT IN ('', 'N/A') AND NOT regexp_matches(trim(IDENTIFIER_ISIN), '^0+$')) isin,
        arg_min(IDENTIFIER_TICKER, try_cast(IDENTIFIERS_ID AS BIGINT)) FILTER (WHERE upper(trim(coalesce(IDENTIFIER_TICKER, ''))) NOT IN ('', 'N/A')) ticker
        FROM {_csv(files['IDENTIFIERS'])} GROUP BY 1""")
    con.execute(f"""CREATE TABLE pos AS SELECT h.ACCESSION_NUMBER acc, try_cast(h.HOLDING_ID AS BIGINT) hid, h.ISSUER_NAME, h.ISSUER_TITLE,
        h.ISSUER_LEI, h.ISSUER_CUSIP, i.isin, i.ticker, h.PERCENTAGE, h.CURRENCY_VALUE, h.BALANCE, h.UNIT, h.ASSET_CAT, h.OTHER_ASSET,
        h.ISSUER_TYPE, h.OTHER_ISSUER, h.INVESTMENT_COUNTRY, h.DERIVATIVE_CAT
        FROM {_csv(files['FUND_REPORTED_HOLDING'])} h LEFT JOIN ident i ON i.hid = h.HOLDING_ID
        WHERE h.ACCESSION_NUMBER IN (SELECT acc FROM picked) ORDER BY acc, hid""")


def _bulk_fund(r: dict) -> dict:
    cik = r["cik"]
    dur, ig = nport.bond_metrics(r["na"], r["dv01"], r["cs_ig"], r["cs_hy"])
    if cik is None:   # no REGISTRANT table: the accession's filer prefix still opens the filing folder
        cik = int(r["acc"].split("-")[0])
    return {"series_key": r["sk"], "name": _clean(r["SERIES_NAME"]) or _clean(r["reg_name"]), "lei": _ident(r["SERIES_LEI"]),
            "net_assets": r["na"], "report_date": r["rd"], "filed": r["filed"], "form": r["form"], "accession": r["acc"],
            "url": _filing_url(cik, r["acc"]), "dur": dur, "ig": ig}


def _coded(code, other) -> str | None:
    """A category as coded (EC, RF, CORP, ...). The filer's own words stand in only where the code is OTHER (or blank),
    as in the filing XML, so a holding coded RF stays a fund even when a description came with it."""
    code = _clean(code)
    if code is None or code.upper() == "OTHER":
        return _clean(other) or code
    return code


def _bulk_position(n: int, row: tuple) -> dict:
    (_, _, name, title, lei, cusip, isin, ticker, pct, value, balance, unit, asset, other_asset, issuer, other_issuer, country, deriv) = row
    pct = _num(pct)
    return {"n": n, "name": _clean(name), "title": _clean(title), "lei": _ident(lei), "cusip": _ident(cusip), "isin": _ident(isin),
            "ticker": _clean(ticker), "pct": None if pct is None else pct / 100, "value_usd": _num(value), "balance": _num(balance),
            "unit": _clean(unit), "asset_cat": _coded(asset, other_asset), "issuer_cat": _coded(issuer, other_issuer),
            "country": _clean(country), "deriv_cat": _clean(deriv)}


def _stream_groups(cur, size: int = 20000):
    """(accession, [row, ...]) from a cursor ordered by accession, one accession in memory at a time."""
    def rows():
        while True:
            chunk = cur.fetchmany(size)
            if not chunk:
                return
            yield from chunk
    for acc, grp in itertools.groupby(rows(), key=lambda r: r[0]):
        yield acc, list(grp)


def load_bulk(conn, zip_path: Path) -> int:
    """Load a quarterly N-PORT data set: the latest filing of every series. Returns the number of funds written."""
    zip_path = Path(zip_path)
    m = _QUARTER.search(zip_path.name)
    quarter = f"{m.group(1)}q{m.group(2)}" if m else None
    if quarter is None:
        log.warning("no quarter in %s: bulk_loaded will not be set", zip_path.name)
    root = _tmp_root(conn)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=root))
    written = 0
    try:
        files = _extract(zip_path, work)
        con = duckdb.connect(str(work / "work.duckdb"))
        try:
            _build_tables(con, files)
            cols = ["acc", "sk", "SERIES_NAME", "SERIES_LEI", "na", "rd", "filed", "form", "cik", "reg_name", "dv01", "cs_ig", "cs_hy"]
            picked = {r[0]: dict(zip(cols, r)) for r in con.execute(f"SELECT {', '.join(cols)} FROM picked").fetchall()}
            for acc, rows in _stream_groups(con.execute("SELECT * FROM pos ORDER BY acc, hid")):
                written += _store_bulk_fund(conn, picked.pop(acc), [_bulk_position(i, r) for i, r in enumerate(rows, 1)])
            for r in picked.values():     # picked filings that came with no holdings rows
                written += _store_bulk_fund(conn, r, [])
            skipped = con.execute("SELECT count(*) FROM cand WHERE sk IS NULL").fetchone()[0]
            if skipped:
                log.warning("bulk: %d filings have no series id and no registrant CIK; skipped", skipped)
            filings = con.execute("SELECT acc, sk, cik, rd, filed, form FROM cand")
            with store.transaction(conn):
                while True:
                    chunk = filings.fetchmany(50000)
                    if not chunk:
                        break
                    _record(conn, [(a, sk, None if cik is None else str(cik), rd, filed, form) for a, sk, cik, rd, filed, form in chunk])
                if quarter:
                    store.set_meta(conn, "bulk_loaded", quarter)
        finally:
            con.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return written


def _store_bulk_fund(conn, r: dict, positions: list[dict]) -> int:
    fund = _bulk_fund(r)
    if not is_newer(_stored(conn, fund["series_key"]), fund):
        return 0
    if store.replace_fund(conn, fund, positions):
        return 1
    log.warning("bulk: %s filed with no holdings; kept the stored ones", fund["series_key"])
    return 0


def bulk_due(conn) -> str | None:
    """URL of the next quarterly set when the SEC has posted it, else None.

    With no `bulk_loaded` yet, the newest posted set among the last few quarters. A 404 means "not posted";
    any other failure is raised, so it is not mistaken for "nothing new".
    """
    last = store.get_meta(conn, "bulk_loaded")
    if last:
        candidates = [_next_quarter(int(last[:4]), int(last[5]))]
    else:
        t = _today()
        y, n = t.year, (t.month - 1) // 3 + 1
        candidates = []
        for _ in range(COLD_START_QUARTERS):
            candidates.append((y, n))
            y, n = (y - 1, 4) if n == 1 else (y, n - 1)
    for y, n in candidates:
        url = BULK_URL.format(q=f"{y}q{n}")
        try:
            net.head(url)
        except net.FetchError as e:
            if e.status == 404:
                continue
            raise
        return url
    return None


# ---- daily new filings -------------------------------------------------

def _accession(path: str) -> str | None:
    name = Path(path).name
    name = name[:-4] if name.endswith(".txt") else name
    return name if _ACCESSION.match(name) else None


def _process(conn, acc: str, form: str, ciks: list[str], day: date) -> int:
    """Fetch, parse and store one filing. Returns 1 if it replaced a fund. Raises when it should be retried."""
    xml, used, transient = None, None, None
    for cik in ciks:
        try:
            xml = net.get(FILING_URL.format(cik=int(cik), acc=acc.replace("-", "")))
            used = cik
            break
        except net.FetchError as e:
            if e.status != 404:
                transient = e
    if xml is None:
        if transient:
            raise transient
        log.warning("%s: no primary_doc.xml under %s; skipped", acc, ciks)
        _record(conn, [(acc, None, str(int(ciks[0])), None, day.isoformat(), form)])
        return 0
    fund, positions = nport.parse_filing(xml, acc, used, day.isoformat(), form)
    cik = str(int(used))
    if not fund.get("series_key") or not fund.get("report_date"):
        log.warning("%s: no series key or report date; skipped", acc)
        _record(conn, [(acc, None, cik, None, day.isoformat(), form)])
        return 0
    wrote = 0
    if is_newer(_stored(conn, fund["series_key"]), fund):
        if store.replace_fund(conn, fund, positions):
            wrote = 1
        else:
            log.warning("%s: parsed with no holdings; kept the stored ones", acc)
    _record(conn, [(acc, fund["series_key"], cik, fund["report_date"], fund["filed"], form)])
    return wrote


def _daily(conn, day: date) -> tuple[int, int, bool]:
    """(funds written, filings that failed and will be retried, whether the day had no index) for one day's index."""
    by_acc: dict[str, dict] = {}
    rows = edgar.form_idx(day)
    for row in rows:
        if row["form"] not in FORMS:
            continue
        acc = _accession(row["path"])
        if acc is None:
            continue
        entry = by_acc.setdefault(acc, {"form": row["form"], "ciks": []})
        if row["cik"] not in entry["ciks"]:
            entry["ciks"].append(row["cik"])
    written = failed = 0
    for acc, e in by_acc.items():
        if conn.execute("SELECT 1 FROM filings WHERE accession = ?", (acc,)).fetchone():
            continue
        try:
            written += _process(conn, acc, e["form"], e["ciks"], day)
        except net.FetchError as ex:
            failed += 1
            log.warning("%s: fetch failed (%s); will retry", acc, ex.status)
        except ET.ParseError as ex:
            failed += 1
            log.warning("%s: filing did not parse (%s); will retry", acc, ex)
        except Exception:
            failed += 1
            log.exception("%s: failed; will retry", acc)
    return written, failed, isinstance(rows, edgar.NoIndex)


def daily(conn, day: date) -> int:
    """Take the day's new N-PORT filings. Returns the number of funds written."""
    return _daily(conn, day)[0]


def catch_up(conn, today: date) -> int:
    """Run `daily` for each weekday after `daily_through` up to today minus two days (LAG_DAYS), at most MAX_DAYS a run.

    The lag is deliberate: EDGAR posts a day's form index that evening, and a day with no index reads as a holiday,
    so an early-morning run cannot tell yesterday's not-yet-posted index from a holiday. Reading it would
    silently lose that day's filings until the next bulk set.

    With no `daily_through` it starts the day after the loaded bulk quarter ends. A day that had failed
    fetches stays in meta `daily_retry` and is tried again first on the next runs (MAX_RETRIES times).

    A weekday with no index (a holiday) is skipped. The run of such weekdays is kept in meta `daily_misses` across runs;
    a later weekday that has an index ends it. When the run still stands at edgar.OUTAGE_DAYS or more after the last day
    read, that is an outage: `daily_through` goes back to the day before the run began, so those days are read again,
    and edgar.IndexOutage is raised (the step's failure signal). Reading on past the third miss within a run lets a real
    cluster of closures (a holiday with extra closing days around it) clear as soon as a day with an index is in reach.

    Every weekday skipped that way also goes into meta `daily_recheck`. The next run asks for each once more, reads it if
    its index is there now, and drops it either way. A refusal (edgar.no_such_file is false) raises out of here before
    `daily_through` moves past that day.
    """
    written = 0
    retry = json.loads(store.get_meta(conn, "daily_retry") or "{}")
    recheck = json.loads(store.get_meta(conn, "daily_recheck") or "[]")
    misses = json.loads(store.get_meta(conn, "daily_misses") or "[]")
    for key in sorted(retry):
        w, failed, missing = _daily(conn, date.fromisoformat(key))
        written += w
        failed = failed or missing        # the day had an index before: its absence now is a fetch problem
        if failed and retry[key] + 1 < MAX_RETRIES:
            retry[key] += 1
        else:
            if failed:
                log.error("giving up on %s after %d tries; the next bulk set will cover it", key, MAX_RETRIES)
            del retry[key]
    for key in list(recheck):          # after the retries, so a day's failed filings wait for the next run
        w, failed, missing = _daily(conn, date.fromisoformat(key))
        written += w
        if failed:
            retry[key] = 1
        if missing:
            log.info("catch_up: still no daily index for %s", key)
        else:
            log.warning("catch_up: the daily index for %s turned up late; read now", key)
            misses = [m for m in misses if m > key]     # it was not a closure: the run of misses starts after it
        recheck.remove(key)
        with store.transaction(conn):
            store.set_meta(conn, "daily_recheck", json.dumps(recheck))
            store.set_meta(conn, "daily_misses", json.dumps(misses))
            store.set_meta(conn, "daily_retry", json.dumps(retry))
    through = store.get_meta(conn, "daily_through")
    if through:
        start = date.fromisoformat(through) + timedelta(days=1)
    else:
        loaded = store.get_meta(conn, "bulk_loaded")
        start = _quarter_end(loaded) + timedelta(days=1) if loaded else None
    if start is None:
        log.warning("catch_up: no daily_through and no bulk quarter loaded; nothing to start from")
        store.set_meta(conn, "daily_retry", json.dumps(retry))
        return written
    end, d, done = today - timedelta(days=LAG_DAYS), start, 0
    while d <= end and done < MAX_DAYS:
        if d.weekday() < 5:
            w, failed, missing = _daily(conn, d)
            written += w
            done += 1
            if failed:
                retry[d.isoformat()] = 1
            if missing:
                log.info("catch_up: no daily index for %s; skipped", d)
                recheck.append(d.isoformat())
            elif len(misses) >= edgar.OUTAGE_DAYS:
                log.warning("catch_up: no daily index from %s to %s, but %s has one: those were closures", misses[0], misses[-1], d)
            misses = edgar.weekday_misses(misses, d, not missing)
        with store.transaction(conn):
            store.set_meta(conn, "daily_through", d.isoformat())
            store.set_meta(conn, "daily_misses", json.dumps(misses))
            store.set_meta(conn, "daily_recheck", json.dumps(recheck))
            store.set_meta(conn, "daily_retry", json.dumps(retry))
        d += timedelta(days=1)
    store.set_meta(conn, "daily_retry", json.dumps(retry))
    if len(misses) >= edgar.OUTAGE_DAYS:
        with store.transaction(conn):
            store.set_meta(conn, "daily_through", (date.fromisoformat(misses[0]) - timedelta(days=1)).isoformat())
            store.set_meta(conn, "daily_misses", "[]")
            # those days are read again from daily_through: no need to look at them a second time
            store.set_meta(conn, "daily_recheck", json.dumps([k for k in recheck if k < misses[0]]))
        raise edgar.IndexOutage(f"no EDGAR daily index for {len(misses)} weekdays in a row ({misses[0]} to {misses[-1]}); "
                                "they will be read again next run")
    return written
