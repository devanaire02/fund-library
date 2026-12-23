# A.A.I. fund library

A free library of fund holdings, costs and tax inputs for client-education tools. A Python pipeline runs once a day on
GitHub Actions, keeps its working state in SQLite (carried between runs by the Actions cache) and publishes static JSON
on GitHub Pages. Nothing is committed except `version.json`.

Published at `https://devanaire02.github.io/fund-library/`.

## Sources

SEC EDGAR (N-PORT holdings, prospectus fee and return data, company facts, ticker files), TickerInside for fresher ETF
holdings (credit: "Some ETF holdings: TickerInside (tickerinside.com), CC BY 4.0"), OpenFIGI for identifier mapping,
GLEIF and Wikidata for country and industry, Tiingo for trailing yields (prices are used to calculate, never published).
A TickerInside file replaces an ETF's SEC filing only when at most 5% of its stock weight is in lines that match no company
(with no SEC filing it is used as it is), so `sources.tickerinside.accepted` in the manifest can count files that are not used.
Puerto Rico, the U.S. Virgin Islands, Guam, American Samoa and the Northern Mariana Islands are published as `US`.

## Published files (schema 1)

Every ratio is a decimal fraction (`0.0003` is 0.03%). Dates are `YYYY-MM-DD`; timestamps are UTC with `Z`. A value that
is unknown is absent or `null`, never `0`. No file carries a CUSIP or ISIN, not even inside a name.

| File | What it holds |
| --- | --- |
| `manifest.json` | `schema`, `version` (`YYYY-MM-DD.run number`), `built`, `sources` (per source: `ok`, plus `through`, `bulk`, `backlog`, `accepted`, `attribution`, `month` and `waiting` (sec_facts: the month last built, and why a month is being held back) where they apply), `counts` (`tickers`, `funds`, `fees`, `securities`, `stocks`, `dropped`) |
| `tickers.json` | ticker to `{s: series, c: class, k: etf/mf/mmf/trust/cef/interval/etn, n: name, nf?: name as filed, asset?}`; `n` is how the name reads and `nf` the name exactly as the filing gives it, present only where it differs from `n` (see Fund names) |
| `fees.json` | class id to `{g gross, n net, wv waiver, we waiver end, b1 12b-1, af acquired-fund fees, fl front load, dl deferred load, to turnover, x10 cost on $10,000 in year 1, ib interest on borrowings, d date, url, src}`; a class with no fee data is absent |
| `tax.json` | class id to `{tcr: {1,5,10}, d, mix, yld, yld_asof, yfrom?}` (tax cost ratios, the tax mix of distributions, trailing yield). The yield is measured on one class of a fund; `yfrom` is that class's id, present only on the other classes, whose `yld` is the measured one plus its net expense ratio less theirs (never below 0). Where either expense ratio is unknown, no yield is copied |
| `stocks.json` | ticker to `{k company key, n, c country, sec, sz, ss}` for individual US-listed stocks. `k` is the key the same company carries in the `h/` files' positions, so a page can merge a stock a client holds with the same company inside a fund; the share classes of one company (GOOG, GOOGL) share it. Tickers are written as the fund files compare them (`BRK.B`, not `BRK/B`). A fund ticker, a `CODE.XX` line, and a ticker whose holders name no clear company are left out; a field that is unknown is left out of its entry, never written as 0 |
| `regions.json` | ISO two-letter country code to A.A.I. region (`US` to `north_america`, `KR` to `asia_developed`), so a page can place a company by its `c`; a country that is not listed is not classified |
| `h/{file}.json` | one per fund series; `file` is the series key with `:` replaced by `_`. Header (`n` the series name as it reads, `nf` as filed, only where they differ), `fof` (underlying funds), `x` (allocation, sector, region, size and style, bond mix), `pos` (positions at least 0.01% of the fund), `other`, `alt` |
| `index.html` | a one-paragraph description |

Inside `x.bond` of an `h/` document:

- `dur` is the duration of the fund's bond holdings, in years (a 60/40 fund reports its bonds' duration, not a figure
  diluted by its stocks and cash). A fund that holds bonds directly: the filed duration (dv01 over the whole fund's net
  assets) divided by its long bond share, and `null` when bonds are under 2% of the fund. A fund of funds: the
  weighted mean of its underlying funds' bond-part durations (each worked out the same way; a child under 2% bonds is skipped).
- `ig` is the investment-grade share of the fund's credit-spread sensitivity, 0 to 1 (investment-grade spread risk over
  investment-grade plus high-yield spread risk, as the fund filed it). A fund of funds takes the weighted mean of its
  underlying funds' values. It is not a share of holdings by value.

A fund document that would carry a CUSIP or ISIN, or a number that is not finite, is dropped rather than published and
is counted in `manifest.counts.dropped`. The same problem in a global file stops the build.

## Size and style

`sz` (L, M, S) and `ss` (size and style, such as `LG`) are this library's own grid (`pipeline/style.py`), redone once a month. Size is
where a company sits in its market's cumulative weight (VTI for U.S. companies, VXUS for the rest), largest first: the first 70% is large, the
next 20% mid, the rest small. Style is worked out for U.S. companies only, from their annual reports: within each size band a company is ranked
on five value and four growth measures, and the band is split into thirds by number of companies, not by weight: V (value), B (blend) and
G (growth). A company with too few measures gets no style. Where a company filed under a new holding company,
`data/cik_predecessors.json` names the earlier filer so its history counts. The build log lists the largest large and mid companies left
without a style.

## Fund names

A filing's name is often awkward: all capitals, the brand left out, the class repeating the series, a trademark mark. The pipeline keeps
the filed name in the state database and `pipeline/names.py` works out how it reads when the site is written, in `tickers.json` and in
the header of each `h/` document. `n` is the name to show and `nf` the name exactly as filed, published only where the two differ.
`fees.json` carries no names (its `n` is the net expense ratio). Where the filing and a better-known name disagree, the
better-known one wins; otherwise the name reads as filed: `n` falls back to the filed name (cleaned only by rules 2 to 6) when no
street name applies.

Rules (1 overrides the others; 2 to 6 all apply, in this order):

1. A street name in `data/names.json` under `street`, keyed by ticker or class id, replaces everything. Each entry names the sponsor page it
   was checked on. A ticker row takes its own street name. An `h/` header is for a whole series, so it takes a street name only when the series
   has exactly one ticker, or one street name covers every ticker of the series; otherwise the header keeps the series name.
2. `(R)`, `(TM)`, `®`, `™`, a trailing `, Inc.` / `Inc` and a trailing `, Series 1` come out.
3. A part with no lowercase letters becomes title case: of, and, the, for, in, on, at, to, a, an and & stay lower (except first),
   acronyms stay as written (ETF, S&P, U.S., MSCI, ESG, REIT, AI, TIPS, PIMCO, SPDR, Roman numerals, and two-to-four-letter words with no vowel),
   brands with their own capitals are written their way (ProFunds, DoubleLine, ClearBridge, iShares, JPMorgan),
   and hyphenated and slashed words are cased piece by piece. A part that already has a lowercase letter is never touched.
4. A Vanguard fund (`Vanguard X Index Fund` or `Vanguard X Fund`) in its `ETF Shares` class reads `Vanguard X ETF`.
5. A registrant listed under `brands` in `data/names.json` gets `American Funds ` in front of the filed series name (Capital Group's lineup; the
   filings of the older funds leave the brand out), without doubling it when the name already starts that way. The stored name is used only
   when the filed name is a short form of it (`Investment Co of America`, `Tax Exempt Bond Fund of America`), so another series of the same
   registrant keeps its own name. Registrants are matched by SEC CIK, never by name alone, so a fund of another family that is named alike
   is not touched.
6. The class is dropped when it repeats the series name or adds nothing (`Shares`, `ETF Shares` on an ETF), and a class that starts with
   the series name keeps only what follows (`Class A`).

Maintenance: when a family's filings leave the brand out, add its registrants to `brands` (CIK without leading zeros, the fund's name, and the
EDGAR page it was checked on). When a widely held fund's familiar name differs from what the rules give, add it to `street` with the sponsor's page.
Nothing here is guessed: an entry without a page that shows the name is not added. The `EUPAC Fund` entry follows the 2025 rename from EuroPacific
Growth Fund; recheck the American Funds names if Capital Group renames more of the lineup.

## Schedule

`.github/workflows/build.yml` runs daily at 09:47 UTC (about 4:47 am ET) and on demand (`cold` loads the latest quarterly
bulk set even if none is due). It runs the tests, restores the cached state, runs `python -m pipeline.build`, saves the
state, deploys `site/` to Pages and commits `version.json`. A failing step prints `::warning::` and the run carries on
with the last good data; the build fails only if publishing fails or the database has no funds.

After publishing, the run summary lists any tickers the lookup service was asked for since the last run, and for each says
whether the library has it now, TickerInside has it but no SEC filing is in yet, or it needs a hand entry.

Locally: `python -m pipeline.build [--cold] [--only STEP]`, where STEP is one of `bulk, catch_up, tickers, fees,
identify, classify, style, fresh, yields, publish`.

## Secrets

Set with `gh secret set NAME -R devanaire02/fund-library`; never commit them.

- `SEC_USER_AGENT`: required. A tool name plus a way to reach the owner, sent on every SEC request.
- `OPENFIGI_API_KEY`: optional. Without it identifier mapping is about 100 times slower.
- `TIINGO_API_KEY`: optional. Without it trailing yields are skipped (`sources.tiingo.skipped`).

## Adding an override

`data/overrides.json` holds hand entries for what the SEC data misses (funds that file no prospectus data, such as
some trusts and older ETFs). Under `funds`, key by ticker:

```json
"SPY": {"kind": "etf", "series_key": "C:884394", "cik": "884394", "name": "SPDR S&P 500 ETF Trust",
        "fees": {"gross": 0.000945, "net": 0.000945}, "src": "https://www.sec.gov/…", "checked": "2026-12-19"}
```

Fees are decimal fractions, `src` is the page they came from and `checked` the date. An override wins over the SEC row
and is published with `src: "override"`. `data/taxmix.json`, `data/sector_fixes.json`, `data/regions.json` and the other
files in `data/` work the same way: each entry names its source and the date it was checked.

## Development

`python -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt && .venv/bin/python -m pytest`

### Trusts and commodity pools

Grantor trusts and commodity pools hold one asset (or a commodity basket) and have no stocks to look through, so they are hand
entries with `kind: "trust"` and an `asset` word that a page shows as "counts as <asset>": `gold`, `silver`, `platinum`,
`palladium`, `bitcoin`, `ether`, `commodities`, `oil`, `natural gas` or `agriculture`, in lowercase. The series key is `X:TICKER`.
The fee is the sponsor fee from the sponsor's latest 10-K or prospectus (named in `src`); for the futures pools it is the
prospectus's total annual operating expenses where that table exists, else the management fee (the entry's `note` says which).
A waiver still running is recorded as `waiver` and `waiver_end`, with `net` after it. Leveraged and inverse products are not tagged.

### Closed-end funds

A registered closed-end fund files N-PORT with no series id, so its holdings are already stored under `C:{cik}` and published as
`h/C_{cik}.json`. It is not in the SEC's mutual-fund ticker file, though; `tickers.closed_end` finds it in the exchange file by
CIK, for each CIK whose latest stored N-PORT has no series id (operating companies and BDCs file no N-PORT, so they never match).
The ticker is written with `k: "cef"`, or `k: "interval"` for a share class of an interval or tender-offer fund (five letters
ending in X, no exchange). A fund's preferred shares and notes trade under symbols of their own and are left out: of a filer's
exchange-traded symbols only the shortest is taken, and a symbol with a mark in it (`GAB-PH`) never is. A symbol on two filers
is skipped. Closed-end fund fees are not collected, so the page shows no fee data for them. The tickers step runs after the
holdings steps because it reads the stored filings; a fund therefore gets its ticker the run after its first N-PORT is loaded.

Source check: `python -m pipeline.probe` (also the `probe` workflow).

## Wanted list

The run summary's "Tickers asked for" table needs two settings; without them the step does nothing. The owner sets them once:

1. Make a token: `openssl rand -hex 24`.
2. Give it to the library: `gh secret set WANTED_TOKEN -R devanaire02/fund-library` (paste it when asked), and
   `gh variable set LOOKUPS_URL -R devanaire02/fund-library --body "<the Worker's URL>"`.
3. Give the same token to the Worker: `npx wrangler secret put WANTED_TOKEN`.

The table checks at most 20 tickers on TickerInside a run; a ticker whose check fails is left out and counted in a closing line.
