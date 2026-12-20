"""Fund fees, loads, turnover and 1/5/10-year returns, from the SEC's prospectus risk/return data sets.

Units: every ratio is a decimal fraction (0.0003 = 0.03%). A value the filing does not carry stays None;
the only value ever filled in is net = gross when no net and no waiver were filed.
"""
from __future__ import annotations

import io
import json
import logging
import math
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime
from pathlib import Path

import duckdb

from pipeline import edgar, net, store

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
RR_BASE = "https://www.sec.gov/files/dera/data/mutual-fund-prospectus-risk/return-summary-data-sets/"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
FIRST_RUN_MONTHS = 18
RR_LOADER = "2"      # bump whenever a change to how the data sets are read means the stored months must be read again
DAILY_CAP = 200
DAILY_FORMS = ("485BPOS", "497")
PRECISION_FLOOR = 0.001

# OEF tag -> fee-row field. The fixture's tag.tsv spells these as listed here; the brief's "...OverOther"
# deferred-load tag is used first and "...OverOfferingPrice" (also in the fixture) is the fallback.
FEE_TAGS = {
    "ExpensesOverAssets": "gross",
    "NetExpensesOverAssets": "net",
    "FeeWaiverOrReimbursementOverAssets": "waiver",
    "DistributionAndService12b1FeesOverAssets": "b12",
    "AcquiredFundFeesAndExpensesOverAssets": "aff",
    "MaximumSalesChargeImposedOnPurchasesOverOfferingPrice": "front_load",
    "MaximumDeferredSalesChargeOverOther": "deferred_load",
    "MaximumDeferredSalesChargeOverOfferingPrice": "deferred_alt",
    "PortfolioTurnoverRate": "turnover",
    "ExpenseExampleYear01": "ex10",
}
RETURN_TAG = "AvgAnnlRtrPct"
RR_RETURN_TAGS = {"AverageAnnualReturnYear01": 1, "AverageAnnualReturnYear05": 5, "AverageAnnualReturnYear10": 10}
QTRS_TO_YEARS = {4: 1, 20: 5, 40: 10}
FEE_FIELDS = ("gross", "net", "waiver", "waiver_end", "b12", "aff", "front_load", "deferred_load", "turnover", "ex10")
DB_FEE_COLS = FEE_FIELDS + ("int_borrow", "filed", "url", "src")
_AFTER_DIST = re.compile(r"AfterTaxesOnDistributions(?!AndSales)")


def _today() -> date:
    return date.today()


TCR_MIN = -0.01  # rounding in filed figures; a real tax cost is never negative
TCR_MAX = 0.25   # above this every filed pair seen was a unit mistake


def tcr(before: float | None, after_dist: float | None) -> float | None:
    """Tax cost ratio: the share of the pre-tax return lost to taxes on distributions.

    None (unknown) when either return is missing or not finite, when either is -100 % or worse (impossible
    for a fund that still exists), or when the ratio falls outside TCR_MIN..TCR_MAX (a tagging or unit
    error in the filing). Inside the band the value is returned as is: nothing is clamped, rounded or repaired.
    """
    if before is None or after_dist is None or not math.isfinite(before) or not math.isfinite(after_dist):
        return None
    if 1 + before <= 0 or 1 + after_dist <= 0:
        return None
    r = 1 - (1 + after_dist) / (1 + before)
    return r if TCR_MIN <= r <= TCR_MAX else None


# ---- reading the data sets ---------------------------------------------

def _read_tsv(path: Path, columns: list[str], where: str = "", params: tuple = ()) -> list[tuple]:
    cols = ", ".join(f'"{c}"' for c in columns)
    sql = (f"SELECT {cols} FROM read_csv(?, delim='\t', header=true, all_varchar=true, quote='', escape='', "
           f"strict_mode=false, null_padding=true, ignore_errors=true)" + (f" WHERE {where}" if where else ""))
    con = duckdb.connect()
    try:
        return con.execute(sql, [str(path), *params]).fetchall()
    finally:
        con.close()


def _num(v) -> float | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _iso(d: str | None) -> str | None:
    d = (d or "").strip()
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if re.fullmatch(r"\d{8}", d) else None


def _date_text(v: str | None) -> str | None:
    v = (v or "").strip()
    for f in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%B %d, %Y", "%b %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(v, f).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


INSTANCE_BASE_AXES = ('ClassAxis', 'LegalEntityAxis', 'DocumentInformationDocumentAxis')


def _is_waiver_end(tag: str) -> bool:
    return "Terminat" in tag and ("Waiver" in tag or "Reimburse" in tag)


def _finish(vals: dict) -> dict:
    """Turn collected facts into one fee row (without ids/filed/url)."""
    deferred = vals.get("deferred_load")
    if deferred is None:
        deferred = vals.get("deferred_alt")
    waiver = vals.get("waiver")
    waiver = -waiver + 0.0 if waiver is not None else None  # (+ 0.0 turns -0.0 into 0.0)
    # filers file waivers negative: flip, so a recoupment (filed positive) is stored negative
    gross, net_ = vals.get("gross"), vals.get("net")
    # A waiver filed with no net: net stays None (no derived net); net = gross only when no waiver was filed.
    if net_ is None and gross is not None and not waiver:
        net_, waiver = gross, None  # no waiver filed: you pay the gross ratio
    return {"gross": gross, "net": net_, "waiver": waiver, "waiver_end": vals.get("waiver_end"), "b12": vals.get("b12"),
            "aff": vals.get("aff"), "front_load": vals.get("front_load"), "deferred_load": deferred,
            "turnover": vals.get("turnover"), "ex10": vals.get("ex10")}


_BASE_DIMS = ("Class=", "LegalEntity=", "DocumentInformationDocument=")


def _extra_dims(otherdims: str) -> list[str]:
    """Dimensions beyond class / series / document: a fact carrying any is a more specific (not the headline) fact."""
    return [p for p in (otherdims or "").split(";") if p and not p.startswith(_BASE_DIMS)]


def _pick(cands: list[tuple]):
    """One value from duplicate facts, whatever their order: no extra dimensions, then latest ddate, then lowest (document, value).

    Candidates are (has_extra_dims, ddate, document, value).
    """
    ordered = sorted(cands, key=lambda c: (c[2], c[3]))
    ordered.sort(key=lambda c: c[1], reverse=True)
    ordered.sort(key=lambda c: c[0])
    return ordered[0][3]


def parse_rr(folder: Path) -> tuple[list[dict], list[dict], dict[str, str]]:
    folder = Path(folder)
    subs = {r[0]: r for r in _read_tsv(folder / "sub.tsv", ["adsh", "cik", "filed"])}
    scn = _read_tsv(folder / "scn.tsv", ["adsh", "seriesid", "seriesname", "classid", "classname"])
    names = {c: f"{sn} — {cn}" for _, _, sn, c, cn in scn if c}
    series_classes: dict[tuple, set] = {}
    for adsh, sid, _, cid, _ in scn:
        if cid:
            series_classes.setdefault((adsh, sid), set()).add(cid)

    ret_tags = [RETURN_TAG, *RR_RETURN_TAGS]
    tags = [*FEE_TAGS, *ret_tags]
    marks = ", ".join("?" for _ in tags)
    num = _read_tsv(folder / "num.tsv", ["adsh", "tag", "ddate", "qtrs", "series", "class", "measure", "otherdims", "document", "value"],
                    f"tag IN ({marks})", tuple(tags))
    for adsh, tag, ddate, qtrs, series, cls, measure, od, document, value in num:
        if cls:
            series_classes.setdefault((adsh, series), set()).add(cls)

    def filed_of(adsh):
        return subs[adsh][2] or ""

    # Facts grouped by (class, filing). One filing supplies a whole row: fields never mix across filings.
    fee_facts: dict[tuple, dict] = {}   # (class, adsh) -> field -> [candidates]
    ret_facts: dict[tuple, dict] = {}   # (class, adsh) -> (years, kind) -> [candidates]
    series_of: dict[tuple, str] = {}
    for adsh, tag, ddate, qtrs, series, cls, measure, od, document, value in num:
        if adsh not in subs:
            continue
        measure, od = measure or "", od or ""
        v = _num(value)
        if v is None:
            continue
        targets = [cls] if cls else sorted(series_classes.get((adsh, series), ()))
        cand = (bool(_extra_dims(od)), ddate or "", document or "", v)
        if tag in FEE_TAGS:
            for c in targets:
                fee_facts.setdefault((c, adsh), {}).setdefault(FEE_TAGS[tag], []).append(cand)
                series_of[(c, adsh)] = series
        elif cls:
            if tag == RETURN_TAG:
                years = QTRS_TO_YEARS.get(int(qtrs)) if str(qtrs).isdigit() else None
            else:
                years = RR_RETURN_TAGS[tag]
            if years is None:
                continue
            dims = f"{measure};{od}"
            if _AFTER_DIST.search(dims):
                kind = "after_dist"
            elif "AfterTaxes" in dims or measure not in ("", "BasedonNAV"):
                continue  # sales-inclusive, market price, indexes
            else:
                kind = "before_tax"
            ret_facts.setdefault((cls, adsh), {}).setdefault((years, kind), []).append(cand)

    # waiver end dates (free-text facts), per (class, filing)
    ends: dict[tuple, list] = {}
    for adsh, tag, ddate, series, cls, document, value in _read_tsv(
            folder / "txt.tsv", ["adsh", "tag", "ddate", "series", "class", "document", "value"]):
        if not _is_waiver_end(tag or "") or adsh not in subs:
            continue
        d = _date_text(value)
        if d:
            for c in ([cls] if cls else sorted(series_classes.get((adsh, series), ()))):
                ends.setdefault((c, adsh), []).append((False, ddate or "", document or "", d))

    # Fee winner per class: the newest filing (tie: larger adsh) that carries ExpensesOverAssets.
    fee_win: dict[str, str] = {}
    for (c, adsh), fields in fee_facts.items():
        if "gross" in fields and (c not in fee_win or (filed_of(adsh), adsh) > (filed_of(fee_win[c]), fee_win[c])):
            fee_win[c] = adsh
    fee_rows = []
    for c, adsh in sorted(fee_win.items()):
        vals = {k: _pick(v) for k, v in fee_facts[(c, adsh)].items()}
        if (c, adsh) in ends:
            vals["waiver_end"] = _pick(ends[(c, adsh)])
        row = _finish(vals)
        row.update({"class_id": c, "series_id": series_of[(c, adsh)] or None, "filed": _iso(filed_of(adsh)),
                    "url": ARCHIVE.format(cik=int(subs[adsh][1]), acc=adsh.replace("-", ""))})
        fee_rows.append(row)

    # Returns: the newest filing that carries any return fact supplies all of that class's rows.
    ret_win: dict[str, str] = {}
    for (c, adsh) in ret_facts:
        if c not in ret_win or (filed_of(adsh), adsh) > (filed_of(ret_win[c]), ret_win[c]):
            ret_win[c] = adsh
    ret_rows = []
    for c, adsh in sorted(ret_win.items()):
        got = {k: _pick(v) for k, v in ret_facts[(c, adsh)].items()}
        for years in sorted({y for y, _ in got}):
            ret_rows.append({"class_id": c, "years": years, "before_tax": got.get((years, "before_tax")),
                             "after_dist": got.get((years, "after_dist")), "filed": _iso(filed_of(adsh))})
    return fee_rows, ret_rows, names


# ---- one filing's XBRL instance ----------------------------------------

def _local(tag: str) -> tuple[str, str]:
    ns, _, name = tag[1:].partition("}") if tag.startswith("{") else ("", "", tag)
    return ns, name


def instance_fee_facts(instance_xml: bytes) -> list[dict]:
    """Fee rows read from one filing's XBRL instance, at the precision the filer typed."""
    root = ET.fromstring(instance_xml)
    ctx: dict[str, tuple] = {}
    for c in root.iter():
        if _local(c.tag)[1] != "context":
            continue
        series = cls = None
        extra = False
        for m in c.iter():
            if _local(m.tag)[1] != "explicitMember":
                continue
            if m.get("dimension", "").split(":")[-1] not in INSTANCE_BASE_AXES:
                extra = True
            s, k = re.search(r"(?<![A-Za-z0-9])S\d{9}", m.text or ""), re.search(r"(?<![A-Za-z0-9])C\d{9}", m.text or "")
            series = series or (s.group(0) if s else None)
            cls = cls or (k.group(0) if k else None)
        ctx[c.get("id")] = (series, cls, extra)
    per: dict[tuple, dict] = {}
    for el in root:
        ns, name = _local(el.tag)
        if "/oef" not in ns:
            continue
        series, cls, extra = ctx.get(el.get("contextRef"), (None, None, False))
        if name in FEE_TAGS:
            v = _num(el.text)
            field = FEE_TAGS[name]
        elif _is_waiver_end(name):
            v, field = _date_text(el.text), "waiver_end"
        else:
            continue
        if v is None:
            continue
        per.setdefault((series, cls), {}).setdefault(field, []).append((extra, "", "", v))
    classes: dict[str, str | None] = {}
    for (series, cls) in per:
        if cls:
            classes[cls] = series
    rows = []
    for cls, series in sorted(classes.items()):
        merged = {}
        for key in ((None, None), (series, None), (series, cls)):
            merged.update(per.get(key, {}))
        vals = {k: _pick(v) for k, v in merged.items()}
        # classes sharing no series on the context still pick up series-less (document-level) facts
        row = _finish(vals)
        row.update({"class_id": cls, "series_id": series, "filed": None, "url": None})
        rows.append(row)
    return rows


def fix_precision(row: dict, instance_xml: bytes) -> dict:
    """The data sets round to four decimals, so 0.00015 reads 0.0001. Take gross and net from the instance when the value is small."""
    facts = {r["class_id"]: r for r in instance_fee_facts(instance_xml)}
    fact = facts.get(row.get("class_id"))
    out = dict(row)
    if fact is None:
        return out
    for key in ("gross", "net"):
        v = out.get(key)
        if v is not None and v < PRECISION_FLOOR and fact.get(key) is not None:
            out[key] = fact[key]
    return out


# ---- the database ------------------------------------------------------

def _upsert_fees(conn, rows: list[dict], src: str, replace_existing: bool = True) -> int:
    cols = ", ".join(("class_id",) + DB_FEE_COLS)
    marks = ", ".join("?" for _ in range(len(DB_FEE_COLS) + 1))
    sets = ", ".join(f"{c} = excluded.{c}" for c in DB_FEE_COLS)
    sql = (f"INSERT INTO fees({cols}) VALUES ({marks}) ON CONFLICT(class_id) DO UPDATE SET {sets} "
           f"WHERE COALESCE(fees.src, '') != 'override' AND (COALESCE(excluded.filed, '') >= COALESCE(fees.filed, '') "
           f"OR (fees.src = 'tickerinside' AND excluded.src LIKE 'sec%'))")     # a filing always beats a republisher's fee row
    n = 0
    for r in rows:
        n += max(conn.execute(sql, [r["class_id"], *[r.get(c) for c in FEE_FIELDS], None, r.get("filed"), r.get("url"), src]).rowcount, 0)
    return n


def _upsert_returns(conn, rows: list[dict]) -> int:
    for r in rows:
        conn.execute("INSERT INTO returns(class_id, years, before_tax, after_dist, filed) VALUES (?,?,?,?,?) "
                     "ON CONFLICT(class_id, years) DO UPDATE SET before_tax = excluded.before_tax, after_dist = excluded.after_dist, "
                     "filed = excluded.filed WHERE COALESCE(excluded.filed, '') >= COALESCE(returns.filed, '')",
                     (r["class_id"], r["years"], r["before_tax"], r["after_dist"], r["filed"]))
    return len(rows)


def _load_overrides() -> dict:
    return json.loads((ROOT / "data" / "overrides.json").read_text(encoding="utf-8"))


def _apply_overrides(conn, overrides: dict) -> int:
    n = 0
    for ticker, e in (overrides.get("funds") or {}).items():
        f = e.get("fees")
        if not f:
            continue
        sym = ticker.strip().upper()
        class_id = e.get("class_id") or f"X:{sym}"
        vals = {k: f.get(k) for k in FEE_FIELDS + ("int_borrow",)}
        conn.execute(f"INSERT OR REPLACE INTO fees(class_id, {', '.join(DB_FEE_COLS)}) VALUES ({', '.join('?' * (len(DB_FEE_COLS) + 1))})",
                     [class_id, *[vals.get(c) for c in FEE_FIELDS], vals["int_borrow"], e.get("checked"), e.get("src"), "override"])
        n += 1
    return n


def _month_after(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def _months_back(today: date, n: int) -> str:
    total = today.year * 12 + today.month - 1 - n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def _extract(zip_bytes: bytes, folder: Path) -> None:
    wanted = {"sub.tsv", "num.tsv", "txt.tsv", "scn.tsv"}
    found = set()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        for info in z.infolist():
            base = Path(info.filename).name.lower()
            if base in wanted and not info.is_dir():
                (folder / base).write_bytes(z.read(info))
                found.add(base)
    if found != wanted:
        raise ValueError(f"zip is missing {sorted(wanted - found)}")


def _instance_files(folder: Path) -> dict[str, str]:
    out = {}
    for adsh, cik, inst in _read_tsv(folder / "sub.tsv", ["adsh", "cik", "instance"]):
        if inst:
            out[ARCHIVE.format(cik=int(cik), acc=adsh.replace("-", ""))] = inst
    return out


def _fix_rows(rows: list[dict], instances: dict[str, str]) -> None:
    cache: dict[str, bytes | None] = {}
    for i, row in enumerate(rows):
        small = any(row.get(k) is not None and row[k] < PRECISION_FLOOR for k in ("gross", "net"))
        url = row.get("url")
        if not small or url not in instances:
            continue
        full = url + instances[url]
        if full not in cache:
            try:
                cache[full] = net.get(full)
            except net.FetchError as e:
                log.warning("instance not fetched (%s): %s", e.status, full)
                cache[full] = None
        if cache[full] is None:
            continue
        try:
            rows[i] = fix_precision(row, cache[full])
        except ET.ParseError:
            log.warning("instance did not parse: %s", full)


def _quarter_end(y: int, q: int) -> date:
    return date(y, 3 * q, 31 if q in (1, 4) else 30)


def _rr_files(month: str, today: date) -> list[str]:
    """The data-set files that may hold a month, in the order to try.

    The SEC keeps only the last two or so months as monthly files (`2026-11`); older months are merged into quarter
    files (`2026q3`), and the quarters of earlier years into year files (`2024`). A quarter file is only tried once
    the quarter is over, and a year file once the year is over: before then neither can exist."""
    y, m = int(month[:4]), int(month[5:7])
    q = (m - 1) // 3 + 1
    files = [month]
    if _quarter_end(y, q) < today:
        files.append(f"{y:04d}q{q}")
    if y < today.year:
        files.append(f"{y:04d}")
    return files


def _load_rr_file(conn, name: str, month: str, out: dict) -> bool:
    """Fetch one data-set zip, parse it and write its rows; meta `rr_loaded` moves to `month` in the same transaction.

    False when the file is not there (404). Raises net.FetchError for any other status, and zipfile.BadZipFile,
    ValueError or duckdb.Error with nothing written. The zip is fetched here, not by the caller, so this frame holds
    the only reference and a quarter or year file is freed once it is extracted, before the parse."""
    try:
        body = net.get(f"{RR_BASE}{name}_rr1.zip")
    except net.FetchError as e:
        if e.status == 404:
            return False
        raise
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        _extract(body, folder)
        del body
        fee_rows, ret_rows, names = parse_rr(folder)
        _fix_rows(fee_rows, _instance_files(folder))
    with store.transaction(conn):
        out["fees"] += _upsert_fees(conn, fee_rows, "sec_rr")
        out["returns"] += _upsert_returns(conn, ret_rows)
        conn.executemany("UPDATE tickers SET name = ? WHERE class_id = ? AND COALESCE(src, '') != 'override'",
                         [(n, c) for c, n in names.items()])
        store.set_meta(conn, "rr_loaded", month)
    return True


def refresh_monthly(conn, *, restart: bool = False) -> dict:
    """Load every data-set month newer than meta `rr_loaded`, oldest first, then apply the overrides' fees last.

    Each month comes from its own monthly file or, when that is gone, from the quarter or year file that holds it
    (see _rr_files). Each file is fetched at most once a run; a month covered by a file already loaded this run counts
    as loaded. Rows a later file repeats are rewritten under the usual rule (filed >= stored).

    When meta `rr_loader` is not RR_LOADER, or `restart` is set, the months already stored are read again: `rr_loaded`
    is cleared (and `rr_loader` set) so the loop starts FIRST_RUN_MONTHS back and keeps its usual progress rules."""
    today = _today()
    seen = store.get_meta(conn, "rr_loader")
    if restart or seen != RR_LOADER:
        why = "restart requested" if restart else f"loader changed ({seen or 'none'} -> {RR_LOADER})"
        with store.transaction(conn):
            store.delete_meta(conn, "rr_loaded")
            store.set_meta(conn, "rr_loader", RR_LOADER)
        log.info("fee data sets: %s; reading the last %d months again", why, FIRST_RUN_MONTHS)
    last = store.get_meta(conn, "rr_loaded")
    month = _month_after(last) if last else _months_back(today, FIRST_RUN_MONTHS)
    this = f"{today.year:04d}-{today.month:02d}"
    out = {"months": [], "files": [], "skipped": [], "fees": 0, "returns": 0, "overrides": 0, "error": None}
    tried: dict[str, bool] = {}          # file -> loaded this run (True) or not there (False)
    while month <= this and out["error"] is None:
        files = _rr_files(month, today)
        covered = any(tried.get(name) for name in files)      # a quarter or year file loaded this run holds the month
        for name in [] if covered else files:
            if name in tried:
                continue
            try:
                loaded = _load_rr_file(conn, name, month, out)
            except (net.FetchError, zipfile.BadZipFile, ValueError, duckdb.Error) as e:
                out["error"] = f"{name}: {e}"
                break
            if not loaded:
                tried[name] = False
                continue
            tried[name] = covered = True
            out["files"].append(name)
            break
        if out["error"] is not None:
            log.error("stopping at %s: %s", month, out["error"])
            break
        if covered:
            store.set_meta(conn, "rr_loaded", month)
            out["months"].append(month)
        else:
            out["skipped"].append(month)
        month = _month_after(month)
    log.info("risk/return data sets: loaded %s; no file for %s", ", ".join(out["files"]) or "none",
             ", ".join(out["skipped"]) or "none")
    with store.transaction(conn):
        out["overrides"] = _apply_overrides(conn, _load_overrides())
    return out


def refresh_daily(conn, day: date) -> int:
    """Upsert fees from the day's new 485BPOS / 497 filings (XBRL instances) of CIKs that own a class with no fees row.

    Every known class in those filings is written under the monthly rule (filed >= stored; override rows are protected).
    Returns the number of rows written.

    A day with no index (a holiday) is skipped. The run of weekdays with none is kept in meta `fees_daily_misses`;
    reaching edgar.OUTAGE_DAYS raises edgar.IndexOutage, the step's failure signal. A day with an index ends the run."""
    found = edgar.form_idx(day)
    missing = isinstance(found, edgar.NoIndex)
    misses = edgar.weekday_misses(json.loads(store.get_meta(conn, "fees_daily_misses") or "[]"), day, not missing)
    store.set_meta(conn, "fees_daily_misses", json.dumps(misses))
    if missing:
        log.info("fees: no daily index for %s; skipped", day)
        if len(misses) >= edgar.OUTAGE_DAYS and misses[-1] == day.isoformat():
            raise edgar.IndexOutage(f"no EDGAR daily index for {len(misses)} weekdays in a row ({misses[0]} to {misses[-1]})")
        return 0
    rows = [r for r in found if r["form"] in DAILY_FORMS]
    known = {c for (c,) in conn.execute("SELECT class_id FROM tickers WHERE class_id IS NOT NULL")}
    ciks = {str(int(c)) for (c,) in conn.execute(
        "SELECT DISTINCT t.cik FROM tickers t LEFT JOIN fees f ON f.class_id = t.class_id WHERE f.class_id IS NULL AND t.cik IS NOT NULL")}
    wanted = [r for r in rows if str(int(r["cik"])) in ciks][:DAILY_CAP]
    written = 0
    for r in wanted:
        cik = str(int(r["cik"]))
        acc = Path(r["path"]).stem.replace("-", "")
        folder = ARCHIVE.format(cik=cik, acc=acc)
        try:
            listing = net.get_json(folder + "index.json")
            names = [i["name"] for i in listing["directory"]["item"]]
            inst = next((n for n in names if n.lower().endswith("_htm.xml")), None) or \
                next((n for n in names if re.search(r"(-|\.)ins(\.xml)?$", n.lower())), None)
            if inst is None:
                continue
            facts = instance_fee_facts(net.get(folder + inst))
        except (net.FetchError, ET.ParseError, KeyError, TypeError, ValueError) as e:
            log.warning("filing skipped %s: %s", folder, e)
            continue
        new = [f for f in facts if f["class_id"] in known and (f["gross"] is not None or f["net"] is not None)]
        for f in new:
            f["filed"] = f"{r['date'][:4]}-{r['date'][4:6]}-{r['date'][6:8]}"
            f["url"] = folder
        if new:
            with store.transaction(conn):
                written += _upsert_fees(conn, new, "sec_xbrl")
    return written
