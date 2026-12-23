"""Securities: one row per stock issuer, with a sector, a country and a region.

Sources, all free, none of them guessed:
- sector: A.A.I.'s own fixes by ticker or issuer key, then the SEC industry code (SIC),
  then Wikidata's industry for the company's ISIN. Nothing found means no sector (None).
- country: the headquarters country in GLEIF, then the most common country N-PORT filings
  give for the issuer. Nothing found means None.
- region: from the country; no country means `not_classified`.

Each refresh function runs inside a time budget, checks the clock before every request,
writes after every request, and lets one failed request go: what is not yet done is
simply still pending for the next run.

GLEIF answers and Wikidata answers are kept in their own small tables (`gleif`,
`wikidata`), so `assign` can be re-run at any time and always gives the same result
from the same facts.
"""
from __future__ import annotations

import collections
import datetime as dt
import functools
import json
import re
import time
import urllib.parse
from pathlib import Path

from pipeline import identify, net, store

DATA = Path(__file__).resolve().parent.parent / "data"

SECTORS = ("technology", "communication", "healthcare", "financials", "real_estate", "energy", "utilities",
           "consumer_defensive", "consumer_cyclical", "industrials", "materials")
NOT_CLASSIFIED = "not_classified"
US_TERRITORIES = ("PR", "VI", "GU", "AS", "MP")     # published as US everywhere

COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
GLEIF_URL = "https://api.gleif.org/api/v1/lei-records?filter[lei]={leis}&page[size]=200"
WIKIDATA_URL = "https://query.wikidata.org/sparql?format=json&query="
GLEIF_BATCH = 200
WIKIDATA_BATCH = 150

def _now() -> float:
    return time.monotonic()


def _today() -> str:
    return dt.date.today().isoformat()


REGIONS = ("north_america", "latin_america", "united_kingdom", "europe_developed", "europe_emerging",
           "africa_middle_east", "japan", "australasia", "asia_developed", "asia_emerging", NOT_CLASSIFIED)


def _check(name: str, data: dict) -> None:
    """Refuse a data file that uses a sector or region key A.A.I. does not have."""
    if name == "sic_sectors.json":
        values = [r[2] for r in data["ranges"]]
    elif name == "wikidata_industries.json":
        values = list(data["map"].values())
    elif name == "sector_fixes.json":
        values = list(data["fixes"].values())
    else:
        values = None
    if values is not None and (bad := set(values) - set(SECTORS)):
        raise ValueError(f"{name}: unknown sector {sorted(bad)}")
    if name == "regions.json" and (bad := set(data["regions"].values()) - set(REGIONS)):
        raise ValueError(f"{name}: unknown region {sorted(bad)}")
    if name == "exchanges.json" and (bad := sorted(f"{k}: {v}" for k, v in data["exchanges"].items()
                                                   if not (re.fullmatch(r"[A-Z0-9]{2}", k) and re.fullmatch(r"[A-Z]{2}", v)))):
        raise ValueError(f"{name}: not an exchange code and a two-letter country {bad}")


@functools.cache
def _data(name: str) -> dict:
    data = json.loads((DATA / name).read_text(encoding="utf-8"))
    _check(name, data)
    return data


def sector_for_sic(sic) -> str | None:
    """A.A.I. sector for a 4-digit SEC industry code (string or number); None when unknown."""
    text = str(sic).strip() if sic is not None else ""
    if not text.isdigit():
        return None
    code = int(text)
    for lo, hi, sector in _data("sic_sectors.json")["ranges"]:
        if lo <= code <= hi:
            return sector
    return None


def listing_country(exch: str | None) -> str | None:
    """ISO two-letter country of the market an OpenFIGI exchange code names; None when the code is missing or not known."""
    return _data("exchanges.json")["exchanges"].get((exch or "").strip().upper())


def home_country(country: str | None) -> str | None:
    """The country as published: a U.S. territory is the United States, anything else is left as it is."""
    return "US" if (country or "").strip().upper() in US_TERRITORIES else country


def region_for(country: str | None) -> str:
    """A.A.I. region for an ISO two-letter country; `not_classified` when unknown."""
    return _data("regions.json")["regions"].get((home_country(country) or "").strip().upper(), NOT_CLASSIFIED)


def regions() -> dict:
    """ISO two-letter country to A.A.I. region, as published in regions.json."""
    return _data("regions.json")["regions"]


def _fix_for(key: str, ticker: str | None, us_listing: bool = True) -> str | None:
    """A.A.I.'s fix: by issuer key always; by ticker only when the listing is a US one (or not known to be foreign)."""
    fixes = _data("sector_fixes.json")["fixes"]
    return fixes.get(key) or (fixes.get(ticker.upper()) if ticker and us_listing else None)


def _is_us_listing(issuers: dict, key: str) -> bool:
    info = issuers.get(key)
    return not (info and info["listings"]) or _listing(info["listings"])[2]


def _country(value) -> str | None:
    text = (value or "").strip().upper()
    return home_country(text) if len(text) == 2 and text.isalpha() else None


# ---- grouping positions into issuers ---------------------------------------------------------

def _scan(conn) -> dict[str, dict]:
    """Every held stock issuer, by issuer key, with what its positions say about it.

    Keyed exactly as `rollup` keys a position (`identify.position_key`), so a position the rollup reads under its
    security's majority LEI is counted under that LEI here too, not as a row of its own."""
    figi_lei = identify.figi_leis(conn)
    rows = conn.execute(
        f"""SELECT p.lei, p.name, p.title, p.isin, p.cusip, p.country, MIN(p.series_key), MIN(p.n), COUNT(*),
                   m.figi, m.ticker, m.name, m.exch,
                   CASE WHEN m.ticker IS NOT NULL THEN GROUP_CONCAT(DISTINCT {identify.REGISTRANT}) END
            FROM positions p LEFT JOIN idmap m ON m.id = COALESCE(p.isin, p.cusip) {identify.REGISTRANT_JOIN}
            WHERE p.asset_cat IN ('EC', 'EP')
            GROUP BY p.lei, p.name, p.title, p.isin, p.cusip, p.country, m.figi, m.ticker, m.name, m.exch""")
    issuers: dict[str, dict] = {}
    for lei, name, title, isin, cusip, country, series, n, count, figi, ticker, id_name, exch, regs in rows:
        if not (lei or name or title or isin or cusip):
            continue                                    # nothing to tell this position from any other
        idrow = {"figi": figi, "ticker": ticker, "name": id_name} if (figi or ticker or id_name) else None
        pos = {"lei": lei, "name": name, "title": title, "isin": isin, "cusip": cusip, "series_key": series, "n": n}
        try:
            key = identify.position_key(pos, idrow, figi_lei)
        except ValueError:
            continue
        info = issuers.setdefault(key, {"names": collections.Counter(), "countries": collections.Counter(),
                                        "isins": set(), "listings": collections.Counter(), "tickers": {}})
        label = (name or title or "").strip()
        if label:
            info["names"][label] += count
        c = _country(country)
        if c:
            info["countries"][c] += count
        if isin and identify.ISIN_RE.match(isin):
            info["isins"].add(isin)
        if ticker or figi:
            info["listings"][(exch == "US", ticker, figi)] += count
        if ticker:                                      # the registrants behind each listing, counted once each
            info["tickers"].setdefault((ticker, listing_country(exch)), set()).update((regs or "").split(","))
    return issuers


def _top(counter: collections.Counter):
    """Most common item; ties go to the smallest, so a rerun gives the same answer."""
    return min(counter, key=lambda k: (-counter[k], k)) if counter else None


def _listing(listings: collections.Counter) -> tuple[str | None, str | None, bool]:
    """(ticker, figi, is_us) of the preferred listing: a US one, one with a ticker, the most positions."""
    if not listings:
        return None, None, False
    us, ticker, figi = min(listings, key=lambda k: (not k[0], k[1] is None, -listings[k], k[1] or "", k[2] or ""))
    return ticker, figi, us


def build_securities(conn) -> int:
    """Upsert one row per issuer key from stock positions, and rewrite `listings` (every ticker each issuer's positions map
    to, the country of that market, how many registrants hold it: see identify.REGISTRANT). Returns the number of
    securities rows written."""
    issuers = _scan(conn)
    ciks: dict[str, str] = {}
    if any(_listing(i["listings"])[0] for i in issuers.values()):
        try:
            for v in net.get_json(COMPANY_TICKERS_URL).values():
                ciks.setdefault(str(v["ticker"]).upper(), str(v["cik_str"]))
        except net.FetchError:
            pass                                        # cik is only a convenience: try again next run
    rows, listings = [], []
    for key, info in issuers.items():
        ticker, figi, _ = _listing(info["listings"])
        lei = key if identify.LEI_RE.match(key) else None
        rows.append((key, _top(info["names"]), ticker, figi, lei, ciks.get(ticker.upper()) if ticker else None))
        listings += [(key, t, country, len(regs)) for (t, country), regs in info["tickers"].items()]
    with store.transaction(conn):
        conn.execute("DELETE FROM listings")            # rebuilt whole: a listing whose positions are gone goes with them
        conn.executemany("INSERT INTO listings(key, ticker, country, n) VALUES(?,?,?,?)", listings)
        conn.executemany(
            """INSERT INTO securities(key, name, ticker, figi, lei, cik) VALUES(?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET name = COALESCE(excluded.name, securities.name),
                 ticker = COALESCE(excluded.ticker, securities.ticker),
                 figi = COALESCE(excluded.figi, securities.figi),
                 lei = COALESCE(excluded.lei, securities.lei),
                 cik = COALESCE(excluded.cik, securities.cik)""", rows)
    return len(rows)


# ---- the three refreshes ----------------------------------------------------------------------

class Progress(int):
    """How many things a refresh settled (it still compares and adds as that plain number), plus how its requests went.

    `attempted` is the requests tried and `errors` those that failed (a 404 the SEC answers on purpose is not an error).
    `outage` is true when something was tried and every try failed: a few misses are not an outage, a dead source is.
    """
    attempted: int
    errors: int

    def __new__(cls, done: int, attempted: int = 0, errors: int = 0):
        self = super().__new__(cls, done)
        self.attempted, self.errors = attempted, errors
        return self

    @property
    def outage(self) -> bool:
        return self.attempted > 0 and self.errors >= self.attempted


def sic_refresh(conn, budget_s: int = 900) -> Progress:
    """Fetch the SEC industry code of every security that has a CIK and no code yet.

    A code the SEC does not give (or a CIK it does not know) is stored as '' so it is not asked again.
    Returns how many securities were settled (a `Progress`: it also says how many requests failed).
    """
    todo = conn.execute("SELECT key, cik FROM securities WHERE cik IS NOT NULL AND cik != '' AND sic IS NULL "
                        "ORDER BY key").fetchall()
    start, done, attempted, errors = _now(), 0, 0, 0
    for key, cik in todo:
        if _now() - start >= budget_s:
            break
        sic = ""
        if str(cik).isdigit():                          # anything else is no CIK: settled as no code
            attempted += 1
            try:
                sic = str(net.get_json(SUBMISSIONS_URL.format(cik=int(cik))).get("sic") or "").strip()
            except net.FetchError as e:
                if e.status != 404:
                    errors += 1
                    continue                            # try again next run
        conn.execute("UPDATE securities SET sic = ? WHERE key = ?", (sic, key))
        done += 1
    return Progress(done, attempted, errors)


def gleif_refresh(conn, budget_s: int = 600) -> Progress:
    """Look up the headquarters country of every security LEI not yet looked up. Returns LEIs settled (a `Progress`)."""
    todo = [r[0] for r in conn.execute(
        "SELECT DISTINCT lei FROM securities WHERE lei IS NOT NULL AND lei NOT IN (SELECT lei FROM gleif) ORDER BY lei")]
    start, done, attempted, errors = _now(), 0, 0, 0
    for i in range(0, len(todo), GLEIF_BATCH):
        if _now() - start >= budget_s:
            break
        batch = todo[i:i + GLEIF_BATCH]
        attempted += 1
        try:
            resp = net.get_json(GLEIF_URL.format(leis=",".join(batch)))
        except net.FetchError:
            errors += 1
            continue
        records = resp.get("data") or []
        if isinstance(records, dict):
            records = [records]
        found = {}
        for rec in records:
            attrs = rec.get("attributes") or {}
            lei = (attrs.get("lei") or rec.get("id") or "").upper()
            found[lei] = _country(((attrs.get("entity") or {}).get("headquartersAddress") or {}).get("country"))
        with store.transaction(conn):                   # an LEI GLEIF did not return is recorded as asked, no answer
            conn.executemany("INSERT OR REPLACE INTO gleif(lei, country, checked) VALUES(?,?,?)",
                             [(lei, found.get(lei), _today()) for lei in batch])
        done += len(batch)
    return Progress(done, attempted, errors)


def _industry_sector(qids) -> str | None:
    """Sector most of a company's mapped industries agree on; a tie goes to the lowest item number."""
    mapping = _data("wikidata_industries.json")["map"]
    votes = [(mapping[q], int(q[1:])) for q in set(qids) if q in mapping]
    counts = collections.Counter(s for s, _ in votes)
    if not counts:
        return None
    return min(counts, key=lambda s: (-counts[s], min(n for t, n in votes if t == s)))


def _sparql(isins: list[str]) -> str:
    values = " ".join(f'"{i}"' for i in isins)
    return "SELECT ?isin ?ind WHERE { VALUES ?isin {" + values + "} ?c wdt:P946 ?isin ; wdt:P452 ?ind }"


def wikidata_refresh(conn, budget_s: int = 600) -> Progress:
    """Ask Wikidata for the industry of securities no fix or SEC code settles. Returns securities asked about (a `Progress`).

    A security Wikidata does not know is still marked checked, so it is not asked again.
    """
    issuers = _scan(conn)
    todo = []                                           # (key, [isin, ...])
    for key, ticker, sic in conn.execute(
            "SELECT key, ticker, sic FROM securities WHERE wikidata_checked IS NULL ORDER BY key").fetchall():
        isins = sorted(issuers.get(key, {}).get("isins", ()))[:3]
        if isins and not _fix_for(key, ticker, _is_us_listing(issuers, key)) and not sector_for_sic(sic):
            todo.append((key, isins))
    batches, current, size = [], [], 0
    for key, isins in todo:
        if current and size + len(isins) > WIKIDATA_BATCH:
            batches.append(current)
            current, size = [], 0
        current.append((key, isins))
        size += len(isins)
    if current:
        batches.append(current)

    start, done, attempted, errors = _now(), 0, 0, 0
    for batch in batches:
        if _now() - start >= budget_s:
            break
        wanted = [i for _, isins in batch for i in isins]
        attempted += 1
        try:
            resp = net.get_json(WIKIDATA_URL + urllib.parse.quote(_sparql(wanted)))
        except net.FetchError:
            errors += 1
            continue
        by_isin = collections.defaultdict(list)
        for b in (resp.get("results") or {}).get("bindings") or []:
            isin, ind = (b.get("isin") or {}).get("value"), (b.get("ind") or {}).get("value")
            if isin and ind:
                by_isin[isin].append(ind.rsplit("/", 1)[-1])
        today = _today()
        with store.transaction(conn):
            for key, isins in batch:
                sector = _industry_sector(q for i in isins for q in by_isin.get(i, ()))
                conn.execute("INSERT OR REPLACE INTO wikidata(key, sector, checked) VALUES(?,?,?)", (key, sector, today))
                conn.execute("UPDATE securities SET wikidata_checked = ? WHERE key = ?", (today, key))
        done += len(batch)
    return Progress(done, attempted, errors)


# ---- putting it together ----------------------------------------------------------------------

def assign(conn) -> None:
    """Set sector, country and region on every security from what is known. Safe to run again."""
    issuers = _scan(conn)
    gleif = {lei: c for lei, c in conn.execute("SELECT lei, country FROM gleif") if c}
    wikidata = dict(conn.execute("SELECT key, sector FROM wikidata WHERE sector IS NOT NULL"))
    updates = []
    for key, ticker, lei, sic in conn.execute("SELECT key, ticker, lei, sic FROM securities").fetchall():
        sector = _fix_for(key, ticker, _is_us_listing(issuers, key)) or sector_for_sic(sic) or wikidata.get(key)
        country = _country(gleif.get(lei)) if lei else None      # an answer stored by an earlier run may be a territory
        country = country or _top(issuers.get(key, {}).get("countries", collections.Counter()))
        updates.append((sector, country, region_for(country), key))
    with store.transaction(conn):
        conn.executemany("UPDATE securities SET sector = ?, country = ?, region = ? WHERE key = ?", updates)
