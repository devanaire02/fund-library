"""Checks every data source from wherever it runs (GitHub's servers, in CI).

Prints a Markdown table; appends it to $GITHUB_STEP_SUMMARY when set.
Exit code 1 if any SEC row fails. Never prints a key or a URL holding one.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse

from pipeline import net

SEC = "SEC"


def _probe(source: str, what: str, url: str, *, method: str = "GET",
           headers: dict | None = None, data: bytes | None = None) -> dict:
    t0 = time.monotonic()
    status, size, note = None, None, ""
    try:
        status, hdrs, body = net.request(url, method=method, headers=headers, data=data, timeout=60)
        if method == "HEAD":
            size = int(hdrs.get("Content-Length") or 0) or None
            note = f"type {hdrs.get('Content-Type', '?')}"
        else:
            size = len(body)
    except net.FetchError as e:
        status, note = e.status, "failed after retries" if e.status in net.RETRY_STATUS or e.status is None else "rejected"
    except Exception as e:  # report, never crash the whole probe
        note = f"{type(e).__name__}"
    ms = round((time.monotonic() - t0) * 1000)
    return {"source": source, "what": what, "status": status, "ms": ms, "bytes": size, "note": note}


def _rows() -> list[dict]:
    rows = []
    add = rows.append
    add(_probe(SEC, "submissions (Apple)", "https://data.sec.gov/submissions/CIK0000884394.json"))
    add(_probe(SEC, "mutual fund tickers", "https://www.sec.gov/files/company_tickers_mf.json"))
    add(_probe(SEC, "N-PORT primary_doc.xml", "https://www.sec.gov/Archives/edgar/data/884394/000141036826123764/primary_doc.xml"))
    zip_url = "https://www.sec.gov/files/dera/data/form-n-port-data-sets/2026q3_nport.zip"
    add(_probe(SEC, "N-PORT bulk zip HEAD", zip_url, method="HEAD"))
    r = _probe(SEC, "N-PORT bulk zip range (last 64 KB)", zip_url, headers={"Range": "bytes=-65536"})
    r["note"] = "expect 206" + ("" if r["status"] == 206 else " (not 206)")
    add(r)
    add(_probe(SEC, "risk/return data set HEAD",
               "https://www.sec.gov/files/dera/data/mutual-fund-prospectus-risk/return-summary-data-sets/2026-11_rr1.zip",
               method="HEAD"))
    add(_probe(SEC, "daily index 2026 Q4", "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/index.json"))
    add(_probe("TickerInside", "fund ARTY", "https://tickerinside.com/api/v1/fund/ARTY.json"))
    figi_headers = {"Content-Type": "application/json"}
    if os.environ.get("OPENFIGI_API_KEY"):
        figi_headers["X-OPENFIGI-APIKEY"] = os.environ["OPENFIGI_API_KEY"]
    r = _probe("OpenFIGI", "map ISIN (Apple)", "https://api.openfigi.com/v3/mapping", method="POST",
               headers=figi_headers, data=json.dumps([{"idType": "ID_ISIN", "idValue": "US0378331005"}]).encode())
    r["note"] = "with key" if os.environ.get("OPENFIGI_API_KEY") else "no key"
    add(r)
    add(_probe("GLEIF", "LEI record (Apple)", "https://api.gleif.org/api/v1/lei-records/HWUPKR0MPOU8FGXBT394"))
    q = urllib.parse.quote('SELECT ?c WHERE { ?c wdt:P946 "US0378331005" } LIMIT 1')
    add(_probe("Wikidata", "SPARQL ISIN lookup", f"https://query.wikidata.org/sparql?format=json&query={q}"))
    if os.environ.get("TIINGO_API_KEY"):
        add(_probe("Tiingo", "daily meta VTI", "https://api.tiingo.com/tiingo/daily/VTI",
                   headers={"Authorization": f"Token {os.environ['TIINGO_API_KEY']}"}))
    else:
        add({"source": "Tiingo", "what": "daily meta VTI", "status": None, "ms": 0, "bytes": None, "note": "skipped, no key"})
    return rows


def _ok(row: dict) -> bool:
    return row["status"] is not None and 200 <= row["status"] < 300


def render(rows: list[dict]) -> str:
    lines = ["| Source | What | HTTP | ms | Bytes | Note |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['source']} | {r['what']} | {r['status'] if r['status'] is not None else '-'} | "
                     f"{r['ms']} | {r['bytes'] if r['bytes'] is not None else '-'} | {r['note']} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    rows = _rows()
    table = render(rows)
    print(table)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Source probe\n\n" + table)
    return 1 if any(r["source"] == SEC and not _ok(r) for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
