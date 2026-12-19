"""Fund fees, loads, turnover and 1/5/10-year returns, from the SEC's prospectus risk/return data sets.

Units: every ratio is a decimal fraction (0.0003 = 0.03%). A value the filing does not carry stays None;
the only value ever filled in is net = gross when no net and no waiver were filed.
"""
from __future__ import annotations

import io
import json
import logging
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


def tcr(before: float, after_dist: float) -> float:
    """Tax cost ratio: the share of the pre-tax return lost to taxes on distributions."""
    return 1 - (1 + after_dist) / (1 + before)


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


def _is_waiver_end(tag: str) -> bool:
    return "Terminat" in tag and ("Waiver" in tag or "Reimburse" in tag)


def _finish(vals: dict) -> dict:
    """Turn collected facts into one fee row (without ids/filed/url)."""
    deferred = vals.get("deferred_load")
    if deferred is None:
        deferred = vals.get("deferred_alt")
    waiver = vals.get("waiver")
    waiver = -waiver if waiver is not None else None  # filers file waivers negative: flip, so a recoupment (filed positive) is stored negative
    gross, net_ = vals.get("gross"), vals.get("net")
    # A waiver filed with no net: net stays None (no derived net); net = gross only when no waiver was filed.
    if net_ is None and gross is not None and not waiver:
        net_, waiver = gross, None  # no waiver filed: you pay the gross ratio
    return {"gross": gross, "net": net_, "waiver": waiver, "waiver_end": vals.get("waiver_end"), "b12": vals.get("b12"),
            "aff": vals.get("aff"), "front_load": vals.get("front_load"), "deferred_load": deferred,
            "turnover": vals.get("turnover"), "ex10": vals.get("ex10")}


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
    num = _read_tsv(folder / "num.tsv", ["adsh", "tag", "ddate", "qtrs", "series", "class", "measure", "otherdims", "value"],
                    f"tag IN ({marks})", tuple(tags))
    for adsh, tag, ddate, qtrs, series, cls, measure, od, value in num:
        if cls:
            series_classes.setdefault((adsh, series), set()).add(cls)

    def rank(adsh, ddate):
        return ((subs.get(adsh) or (None, None, ""))[2] or "", ddate or "", adsh)

    fee_vals: dict[tuple, dict] = {}   # (adsh-independent) class -> field -> (rank, value)
    series_of: dict[str, str] = {}
    adsh_of: dict[str, tuple] = {}     # class -> rank-winning adsh among its fee facts
    ret_vals: dict[tuple, dict] = {}   # (class, years, kind) -> (rank, value)

    for adsh, tag, ddate, qtrs, series, cls, measure, od, value in num:
        if adsh not in subs:
            continue
        measure, od = measure or "", od or ""
        v = _num(value)
        if v is None:
            continue
        targets = [cls] if cls else sorted(series_classes.get((adsh, series), ()))
        if tag in FEE_TAGS:
            for c in targets:
                cur = fee_vals.setdefault(c, {})
                field = FEE_TAGS[tag]
                r = rank(adsh, ddate)
                if field not in cur or r > cur[field][0]:
                    cur[field] = (r, v)
                if c not in series_of or r > adsh_of[c][0]:
                    series_of[c] = series
                    adsh_of[c] = (r, adsh)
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
            key = (cls, years, kind)
            r = rank(adsh, ddate)
            if key not in ret_vals or r > ret_vals[key][0]:
                ret_vals[key] = (r, v)

    # waiver end dates (free-text facts)
    ends: dict[str, tuple] = {}
    for adsh, tag, ddate, series, cls, value in _read_tsv(folder / "txt.tsv", ["adsh", "tag", "ddate", "series", "class", "value"]):
        if not _is_waiver_end(tag or "") or adsh not in subs:
            continue
        d = _date_text(value)
        for c in ([cls] if cls else sorted(series_classes.get((adsh, series), ()))):
            r = rank(adsh, ddate)
            if d and (c not in ends or r > ends[c][0]):
                ends[c] = (r, d)

    fee_rows = []
    for c, fields in sorted(fee_vals.items()):
        vals = {k: v for k, (_, v) in fields.items()}
        if c in ends:
            vals["waiver_end"] = ends[c][1]
        row = _finish(vals)
        adsh = adsh_of[c][1]
        cik = subs[adsh][1]
        row.update({"class_id": c, "series_id": series_of[c] or None,
                    "filed": _iso(subs[adsh][2]),
                    "url": ARCHIVE.format(cik=int(cik), acc=adsh.replace("-", ""))})
        fee_rows.append(row)

    ret_rows = []
    for (c, years) in sorted({(c, y) for c, y, _ in ret_vals}):
        b, a = ret_vals.get((c, years, "before_tax")), ret_vals.get((c, years, "after_dist"))
        if b is None and a is None:
            continue
        filed = max(x[0][0] for x in (b, a) if x)
        ret_rows.append({"class_id": c, "years": years, "before_tax": b[1] if b else None,
                         "after_dist": a[1] if a else None, "filed": _iso(filed)})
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
        for m in c.iter():
            if _local(m.tag)[1] != "explicitMember":
                continue
            s, k = re.search(r"(?<![A-Za-z0-9])S\d{9}", m.text or ""), re.search(r"(?<![A-Za-z0-9])C\d{9}", m.text or "")
            series = series or (s.group(0) if s else None)
            cls = cls or (k.group(0) if k else None)
        ctx[c.get("id")] = (series, cls)
    per: dict[tuple, dict] = {}
    for el in root:
        ns, name = _local(el.tag)
        if "/oef" not in ns:
            continue
        series, cls = ctx.get(el.get("contextRef"), (None, None))
        if name in FEE_TAGS:
            v = _num(el.text)
            field = FEE_TAGS[name]
        elif _is_waiver_end(name):
            v, field = _date_text(el.text), "waiver_end"
        else:
            continue
        if v is None:
            continue
        per.setdefault((series, cls), {})[field] = v
    classes: dict[str, str | None] = {}
    for (series, cls) in per:
        if cls:
            classes[cls] = series
    rows = []
    for cls, series in sorted(classes.items()):
        vals = dict(per.get((None, None), {}))
        vals.update(per.get((series, None), {}))
        vals.update(per.get((series, cls), {}))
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
           f"WHERE COALESCE(fees.src, '') != 'override' AND COALESCE(excluded.filed, '') >= COALESCE(fees.filed, '')")
    n = 0
    for r in rows:
        conn.execute(sql, [r["class_id"], *[r.get(c) for c in FEE_FIELDS], None, r.get("filed"), r.get("url"), src])
        n += 1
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


def refresh_monthly(conn) -> dict:
    """Load every data-set month newer than meta `rr_loaded`, oldest first, then apply the overrides' fees last."""
    today = _today()
    last = store.get_meta(conn, "rr_loaded")
    month = _month_after(last) if last else _months_back(today, FIRST_RUN_MONTHS)
    this = f"{today.year:04d}-{today.month:02d}"
    out = {"months": [], "skipped": [], "fees": 0, "returns": 0, "overrides": 0, "error": None}
    newest = last
    while month <= this:
        url = f"{RR_BASE}{month}_rr1.zip"
        try:
            body = net.get(url)
        except net.FetchError as e:
            if e.status == 404:
                out["skipped"].append(month)
                month = _month_after(month)
                continue
            out["error"] = f"{month}: {e}"
            log.error("stopping at %s: %s", month, e)
            break
        try:
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                _extract(body, folder)
                del body
                fee_rows, ret_rows, names = parse_rr(folder)
                _fix_rows(fee_rows, _instance_files(folder))
        except (zipfile.BadZipFile, ValueError, duckdb.Error) as e:
            out["error"] = f"{month}: {e}"
            log.error("stopping at %s: %s", month, e)
            break
        with store.transaction(conn):
            out["fees"] += _upsert_fees(conn, fee_rows, "sec_rr")
            out["returns"] += _upsert_returns(conn, ret_rows)
            conn.executemany("UPDATE tickers SET name = ? WHERE class_id = ? AND COALESCE(src, '') != 'override'",
                             [(n, c) for c, n in names.items()])
            store.set_meta(conn, "rr_loaded", month)
        out["months"].append(month)
        newest = month
        month = _month_after(month)
    with store.transaction(conn):
        out["overrides"] = _apply_overrides(conn, _load_overrides())
    return out


def refresh_daily(conn, day: date) -> int:
    """Fill fees for share classes that have none, from the day's new 485BPOS / 497 filings (XBRL instances)."""
    rows = [r for r in edgar.form_idx(day) if r["form"] in DAILY_FORMS]
    missing_classes = {c for (c,) in conn.execute(
        "SELECT t.class_id FROM tickers t LEFT JOIN fees f ON f.class_id = t.class_id WHERE f.class_id IS NULL AND t.class_id IS NOT NULL")}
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
        new = [f for f in facts if f["class_id"] in missing_classes and (f["gross"] is not None or f["net"] is not None)]
        for f in new:
            f["filed"] = f"{r['date'][:4]}-{r['date'][4:6]}-{r['date'][6:8]}"
            f["url"] = folder
        if new:
            with store.transaction(conn):
                written += _upsert_fees(conn, new, "sec_xbrl")
            missing_classes -= {f["class_id"] for f in new}
    return written
