"""EDGAR's daily form index: which filings arrived on a given day."""
from __future__ import annotations

import re
from datetime import date

from pipeline import net

DAILY_URL = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/form.{ymd}.idx"
_SPLIT_FORM = re.compile(r"\s{2,}")
OUTAGE_DAYS = 3        # this many weekdays in a row with no index is an outage, not a holiday
MISSING_BODY_MAX = 1024   # the SEC's reply for a file that does not exist is a few hundred bytes of XML, never a page


class NoIndex(list):
    """An empty `form_idx` result that also says the day had no index file (a weekend, a holiday, a closure)."""


class IndexOutage(RuntimeError):
    """No daily index for OUTAGE_DAYS or more weekdays in a row: EDGAR is down or refusing requests."""


def weekday_misses(misses: list[str], day: date, found: bool) -> list[str]:
    """The run of weekdays with no index ending at `day`, given the run ending before it. Weekends leave it alone."""
    if found:
        return []
    if day.weekday() >= 5 or day.isoformat() in misses:
        return misses
    return misses + [day.isoformat()]


def parse_form_idx(text: str) -> list[dict]:
    """Parse a `form.YYYYMMDD.idx` file into {form, company, cik, date, path} rows.

    The file is fixed-width, but names and form types hold spaces, so the last three fields
    (CIK, date, path) are read from the right and the form type from the left.
    Everything up to and including the dashed line is the header and is skipped.
    """
    lines = text.splitlines()
    start = 0
    for i, line in enumerate(lines):
        if line.startswith("-----"):
            start = i + 1
            break
    rows = []
    for line in lines[start:]:
        parts = line.rstrip().rsplit(None, 3)
        if len(parts) != 4:
            continue
        rest, cik, filed, path = parts
        if not path.startswith("edgar/data/") or not cik.isdigit() or not filed.isdigit():
            continue
        bits = _SPLIT_FORM.split(rest.strip(), maxsplit=1)
        rows.append({"form": bits[0].strip(), "company": bits[1].strip() if len(bits) > 1 else "",
                     "cik": cik, "date": filed, "path": path})
    return rows


def no_such_file(e: net.FetchError) -> bool:
    """Whether a 403 or 404 is the SEC saying the file does not exist.

    SEC Archives answer a missing file with 403 (or 404) and a short XML error. A refusal (the "Request Rate Threshold
    Exceeded" or "Undeclared Automated Tool" page) is also a 403, but it is an HTML page: that is not a missing file."""
    if e.status not in (403, 404):
        return False
    if "html" in (e.content_type or "").lower():
        return False
    body = e.body
    if body is None:            # nothing to go on (a reply that could not be read): the status alone
        return True
    head = body[:512].lstrip().lower()
    return len(body) <= MISSING_BODY_MAX and not head.startswith(b"<!doctype html") and b"<html" not in head


def form_idx(day: date) -> list[dict]:
    """The filings indexed for one day. A weekend or holiday has no file: that is an empty NoIndex, not an error.

    The SEC's missing-file reply (see no_such_file) means "no index". A refusal page raises the FetchError, like any
    other failure. A run of missing weekdays is how callers tell an outage from a holiday (OUTAGE_DAYS)."""
    url = DAILY_URL.format(y=day.year, q=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))
    try:
        body = net.get(url)
    except net.FetchError as e:
        if no_such_file(e):
            return NoIndex()
        raise
    return parse_form_idx(body.decode("latin-1"))
