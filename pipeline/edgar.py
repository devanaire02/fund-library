"""EDGAR's daily form index: which filings arrived on a given day."""
from __future__ import annotations

import re
from datetime import date

from pipeline import net

DAILY_URL = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/form.{ymd}.idx"
_SPLIT_FORM = re.compile(r"\s{2,}")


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


def form_idx(day: date) -> list[dict]:
    """The filings indexed for one day. A weekend or holiday has no file: that is [], not an error."""
    url = DAILY_URL.format(y=day.year, q=(day.month - 1) // 3 + 1, ymd=day.strftime("%Y%m%d"))
    try:
        body = net.get(url)
    except net.FetchError as e:
        if e.status == 404:
            return []
        raise
    return parse_form_idx(body.decode("latin-1"))
