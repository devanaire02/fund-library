"""A short table of the tickers the lookup service was asked for, for the run summary.

The lookup service (a Cloudflare Worker) keeps the tickers a page could not find. Once a run, `run` reads that list,
says for each ticker whether the library has it now, whether TickerInside has its holdings but no SEC filing is in yet,
or whether it needs a hand entry, and writes the table to the GitHub step summary. It does nothing without
`LOOKUPS_URL` and `WANTED_TOKEN`, and it never fails the build.
"""
from __future__ import annotations

import os
import re
import urllib.parse

from pipeline import fresh, net, rollup

VALID = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,9}$")   # the lookup service's own ticker pattern
MAX_CHECKS = 20                                      # TickerInside lookups in one run
IN_LIBRARY = "Now in the library"
TI_ONLY = "TickerInside has its holdings; no SEC filing yet"
NOT_FOUND = "Not found: needs a hand entry in data/overrides.json"
NONE_ASKED = "No tickers asked for since the last run."


def fetch_wanted(url: str, token: str, get=net.get_json) -> list[str]:
    """The tickers on the wanted list, in the order the service gives them."""
    data = get(url.rstrip("/") + "/wanted", headers={"Authorization": f"Bearer {token}"})
    rows = data.get("tickers") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("the wanted list has an unexpected shape")
    return [r["t"] for r in rows if isinstance(r, dict) and isinstance(r.get("t"), str)]


def explain(tickers, index, ti_has) -> list[tuple[str, str]]:
    """(ticker, reason) for each wanted ticker: upper-cased, valid, once each, in the order given.

    `index` is a set of the tickers the library knows (as `rollup.norm_ticker` writes them). `ti_has(ticker)` is one
    TickerInside lookup; at most MAX_CHECKS are made, and a ticker whose lookup fails or falls past the cap is left out
    (a failed check is not "Not found")."""
    rows, seen, checks = [], set(), 0
    for raw in tickers:
        t = str(raw).strip().upper()
        if t in seen or not VALID.match(t):
            continue
        seen.add(t)
        if rollup.norm_ticker(t) in index:
            rows.append((t, IN_LIBRARY))
            continue
        if checks >= MAX_CHECKS:
            continue
        checks += 1
        try:
            has = ti_has(t)
        except Exception:
            continue
        rows.append((t, TI_ONLY if has else NOT_FOUND))
    return rows


def summary(rows) -> str:
    lines = ["| Ticker | What happened |", "| --- | --- |"]
    lines += [f"| {t} | {why} |" for t, why in rows]
    return "\n".join(lines) + "\n"


def _ti_has(ticker: str) -> bool:
    """One throttled TickerInside lookup: a 404 is False; any other failure raises."""
    try:
        net.get_json(fresh.API.format(ticker=urllib.parse.quote(ticker.lower(), safe=".")), attempts=1)
        return True
    except net.FetchError as e:
        if e.status == 404:
            return False
        raise


def _library_index(conn) -> set[str]:
    """Every ticker the library answers for: fund tickers and the US listings behind individual stocks."""
    out = {rollup.norm_ticker(t) for (t,) in conn.execute("SELECT ticker FROM tickers")}
    out |= {rollup.norm_ticker(t) for (t,) in conn.execute("SELECT DISTINCT ticker FROM listings WHERE country = 'US' AND ticker IS NOT NULL")}
    out |= {rollup.norm_ticker(t) for (t,) in conn.execute("SELECT ticker FROM securities WHERE ticker IS NOT NULL")}
    out.discard("")
    return out


def _write(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text, end="", flush=True)


def run(conn, env) -> None:
    """Write the wanted-list table. Silent without settings; any failure is a warning, never an error."""
    url = (env.get("LOOKUPS_URL") or "").strip()
    token = (env.get("WANTED_TOKEN") or "").strip()
    if not url or not token:
        return None
    try:
        tickers = fetch_wanted(url, token, get=lambda *a, **k: net.get_json(*a, **k))   # looked up at call time
        if not tickers:
            _write(NONE_ASKED + "\n")
            return None
        failed = []

        def ti_has(t):
            try:
                return _ti_has(t)
            except Exception:
                failed.append(t)
                raise
        rows = explain(tickers, _library_index(conn), ti_has)
        text = "### Tickers asked for since the last run\n\n" + summary(rows)
        if failed:
            text += f"\n{len(failed)} ticker{'s' if len(failed) != 1 else ''} couldn't be checked this run.\n"
        _write(text)
    except Exception as e:
        msg = str(e).replace(token, "***").replace(url, "the lookup service")
        print(f"::warning::wanted: {type(e).__name__}: {msg}", flush=True)
    return None
