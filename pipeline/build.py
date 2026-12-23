"""The daily run: `python -m pipeline.build [--cold] [--only STEP]`.

Each step is wrapped. A failure prints `::warning::{step}: {error}`, marks that step's source `ok: false` and the
run carries on with the last good data. Exit 1 only when publishing fails or the database has no funds.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pipeline import classify, fees, fresh, holdings, identify, net, publish, store, style, taxdata, tickers
from pipeline import wanted as wanted_list   # `wanted` is the set of steps to run in `main`

log = logging.getLogger(__name__)

STEPS = ("bulk", "catch_up", "tickers", "fees", "identify", "classify", "style", "fresh", "yields", "publish")
DB_PATH = "state/library.db"
SITE = Path("site")
TMP = Path("state/tmp")
# which published source each part of a step speaks for
SOURCE_OF = {"tickers": "sec_nport", "bulk": "sec_nport", "catch_up": "sec_nport", "fees": "sec_rr", "identify": "openfigi",
             "classify": "sec_nport", "classify.gleif": "gleif", "classify.wikidata": "wikidata", "style": "sec_facts",
             "fresh": "tickerinside", "yields": "tiingo"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _warn(step: str, err: BaseException) -> None:
    print(f"::warning::{step}: {err}", flush=True)


@contextlib.contextmanager
def timed(step: str):
    """Log how long a step took (`step fees took 69.2 s`), whether or not it failed."""
    start = time.monotonic()
    try:
        yield
    finally:
        log.info("step %s took %.1f s", step, time.monotonic() - start)


class Run:
    """The state of one invocation: the date, the database, and which sources failed."""

    def __init__(self, conn, today: date):
        self.conn, self.today = conn, today
        self.failed: set[str] = set()
        self.skipped_tiingo = False
        self.ran: set[str] = set()       # sources whose steps ran in this invocation

    def guard(self, step: str, fn, *args, **kw):
        """Run one part of a step; on any failure warn, mark its source and return None.

        A step that caught its own failure and said so in its return value (see `outage`) is marked the same way.
        """
        try:
            self.ran.add(SOURCE_OF[step])
            out = fn(*args, **kw)
        except Exception as e:
            _warn(step, e)
            log.exception("step %s failed", step)
            self.failed.add(SOURCE_OF[step])
            return None
        if (why := outage(out)) is not None:
            _warn(step, why)
            self.failed.add(SOURCE_OF[step])
        return out


def outage(out) -> str | None:
    """Why a step's return value says its source is down, or None.

    Steps that catch their own errors report them in what they return: `error` (fees), `stopped` (OpenFIGI, TickerInside),
    `ok: False` (style), a classify `Progress` whose every request failed. A few failed lookups are not an outage.
    A step that is merely waiting (`waiting`) is not one either.
    """
    if isinstance(out, dict):
        if out.get("error"):
            return str(out["error"])
        if out.get("stopped"):
            return str(out["stopped"])
        if out.get("ok") is False:
            return str(out.get("reason") or "step reported ok: false")
    elif isinstance(out, classify.Progress) and out.outage:
        return f"all {out.attempted} requests failed"
    return None


def latest_bulk_url() -> str | None:
    """The newest quarterly N-PORT set the SEC has posted, whatever has been loaded."""
    y, n = holdings._today().year, (holdings._today().month - 1) // 3 + 1
    for _ in range(holdings.COLD_START_QUARTERS):
        url = holdings.BULK_URL.format(q=f"{y}q{n}")
        try:
            net.head(url)
            return url
        except net.FetchError as e:
            if e.status != 404:
                raise
        y, n = (y - 1, 4) if n == 1 else (y, n - 1)
    return None


def step_bulk(run: Run, cold: bool) -> None:
    url = latest_bulk_url() if cold else holdings.bulk_due(run.conn)
    if not url:
        return
    dest = TMP / url.rsplit("/", 1)[1]
    try:
        net.download(url, dest)
        holdings.load_bulk(run.conn, dest)
    finally:
        dest.unlink(missing_ok=True)


def step_identify(run: Run) -> dict:
    out = identify.run(run.conn, budget_s=1200)
    if isinstance(out, dict) and out.get("remaining") is not None:
        store.set_meta(run.conn, "openfigi_backlog", str(out["remaining"]))
    return out


def step_classify(run: Run) -> None:
    conn = run.conn
    run.guard("classify", classify.build_securities, conn)
    run.guard("classify", classify.sic_refresh, conn)
    run.guard("classify.gleif", classify.gleif_refresh, conn)
    run.guard("classify.wikidata", classify.wikidata_refresh, conn)
    run.guard("classify", classify.assign, conn)


SOURCE_NAMES = ("sec_nport", "sec_rr", "tickerinside", "openfigi", "gleif", "wikidata", "tiingo", "sec_facts")


def save_ok(run: Run) -> dict:
    """Record each source's state. A source that ran this time reports this run alone; one that did not keeps its saved value."""
    saved = json.loads(store.get_meta(run.conn, "source_ok") or "{}")
    ok = {k: (k not in run.failed) if k in run.ran else saved.get(k, True) for k in SOURCE_NAMES}
    store.set_meta(run.conn, "source_ok", json.dumps(ok))
    return ok


def sources_doc(run: Run) -> dict:
    """The manifest's `sources`, from the saved per-source state and the progress marks kept in the database."""
    conn, get = run.conn, store.get_meta
    ok = json.loads(get(conn, "source_ok") or "{}")
    ok = {k: ok.get(k, True) for k in SOURCE_NAMES}

    def put(d, **kw):
        d.update({k: v for k, v in kw.items() if v is not None})
        return d
    backlog = get(conn, "openfigi_backlog")
    if backlog is not None:
        backlog = int(backlog)
    else:
        try:
            backlog = len(identify.pending(conn, 10**6))
        except Exception as e:
            _warn("backlog", e)
    accepted = conn.execute("SELECT count(*) FROM fresh WHERE accepted = 1").fetchone()[0]
    tiingo = {"ok": ok["tiingo"]}
    if run.skipped_tiingo:
        tiingo["skipped"] = "no key"
    return {"sec_nport": put({"ok": ok["sec_nport"]}, through=get(conn, "daily_through"), bulk=get(conn, "bulk_loaded")),
            "sec_rr": put({"ok": ok["sec_rr"]}, through=get(conn, "rr_loaded")),
            "tickerinside": {"ok": ok["tickerinside"], "accepted": accepted, "attribution": publish.ATTRIBUTION},
            "openfigi": put({"ok": ok["openfigi"]}, backlog=backlog),
            "gleif": {"ok": ok["gleif"]}, "wikidata": {"ok": ok["wikidata"]}, "tiingo": tiingo,
            "sec_facts": put({"ok": ok["sec_facts"]}, month=get(conn, "style_month"), waiting=get(conn, "style_waiting") or None)}


def step_publish(run: Run) -> bool:
    manifest = publish.write_site(run.conn, SITE, sources_doc(run), today=run.today)
    Path("version.json").write_text(json.dumps({"version": manifest["version"], "built": manifest["built"],
                                                "counts": manifest["counts"]}, indent=1) + "\n", encoding="utf-8")
    if manifest["counts"]["dropped"]:
        print(f"::warning::publish: dropped {manifest['counts']['dropped']} fund documents", flush=True)
    print(f"published {manifest['version']}: {manifest['counts']}", flush=True)
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pipeline.build")
    ap.add_argument("--cold", action="store_true", help="load the latest quarterly bulk set even if none is due, and read the fee data sets again from 18 months back")
    ap.add_argument("--only", choices=STEPS, help="run just this step")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    now = _now()
    conn = store.connect(DB_PATH)
    try:
        run = Run(conn, now.date())
        today = run.today
        key = os.environ.get("TIINGO_API_KEY") or None
        wanted = {args.only} if args.only else set(STEPS)

        def step(name, fn, *a, **kw):
            if name in wanted:
                print(f"step {name}", flush=True)
                with timed(name):
                    return run.guard(name, fn, *a, **kw)

        step("bulk", step_bulk, run, args.cold)
        step("catch_up", holdings.catch_up, conn, today)
        step("tickers", tickers.refresh, conn)       # after the holdings: closed-end funds are found from the stored filings

        if "fees" in wanted:       # the form index is posted the evening of its day, so the daily part asks for yesterday's
            print("step fees", flush=True)
            with timed("fees"):
                run.guard("fees", fees.refresh_monthly, conn, restart=args.cold)
                run.guard("fees", fees.refresh_daily, conn, today - timedelta(days=1))
        step("identify", step_identify, run)
        if "classify" in wanted:
            print("step classify", flush=True)
            with timed("classify"):
                step_classify(run)
        out = step("style", style.refresh, conn, today=today)
        if isinstance(out, dict) and out.get("unstyled"):
            print("style: unstyled (ticker CIK value/growth factors): "
                  + ", ".join(f"{t or '?'} {c or '?'} {v}/{g}" for t, c, v, g in out["unstyled"]), flush=True)
        if "style" in wanted:      # a deferred month shows in the manifest; a run that did anything else clears it
            store.set_meta(conn, "style_waiting", str(out["waiting"]) if isinstance(out, dict) and out.get("waiting") else "")
        step("fresh", fresh.refresh, conn, budget_s=1800, today=today)
        if "yields" in wanted:
            if key is None:
                run.skipped_tiingo = True
                log.info("step yields skipped: no Tiingo key")
            else:
                step("yields", taxdata.yields_refresh, conn, key, max_requests=25, today=today)
        save_ok(run)
        if "publish" not in wanted:
            return 0
        if conn.execute("SELECT 1 FROM funds LIMIT 1").fetchone() is None:
            print("::error::the database has no funds; nothing published", flush=True)
            return 1
        print("step publish", flush=True)
        try:
            with timed("publish"):
                step_publish(run)
        except Exception as e:
            print(f"::error::publish: {e}", flush=True)
            log.exception("publish failed")
            return 1
        try:       # the wanted-list summary is a courtesy: it never changes the exit code
            wanted_list.run(conn, os.environ)
        except Exception as e:
            _warn("wanted", e)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
