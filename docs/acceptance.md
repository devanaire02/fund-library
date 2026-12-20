# First live build: acceptance

Checked December 20, 2026 against the live site, `https://devanaire02.github.io/fund-library/`, built by run
50570099728 (manifest version `2026-12-20.5`, built `2026-12-20T02:50:59Z`).

## Result

`python scripts/acceptance.py`: **51 rows, 0 FAIL** (exit 0). Every ticker row is OK:

| Ticker | Checked | Found |
|---|---|---|
| AIS | net, positions | 0.0075; 56 positions (N-PORT) |
| CHAT | net, positions | 0.0075; 48 positions (N-PORT) |
| ARTY | net, positions | 0.0047; 50 positions (TickerInside file) |
| GFIRX | gross, net, partial | 0.0165; 0.0091; partial |
| FMIHX | net, positions | 0.0084; 25 positions |
| VADAX | net, front load, positions | 0.0052; 0.055; 505 positions |
| FSCHX | net, positions | 0.0068; 29 positions |
| AGTHX | net, front load | 0.0058; 0.0575 |
| FXAIX | net | 0.00015 |
| VTSAX | net, shared file | 0.0004; same `h/` file as VTI |
| VFIFX | fund of funds | 4 underlying funds; the largest stock holding appears with its `via` set |
| SPY | net, positions | 0.000945; 495 positions (TickerInside file) |
| OPOCX | resolves | series S000064618 (override) |
| VTI | size & style coverage | 94.5% of weight has a size & style box (gate: 80%) |

Every source in the manifest reports `ok`: sec_nport, sec_rr, tickerinside, openfigi, gleif, wikidata, tiingo,
sec_facts. Counts: 28,699 tickers, 13,993 funds, 34,607 share classes with fees, 42,615 securities, 0 dropped.

VADAX's expected net ratio is 0.0052: its prospectus filed 2026-12-18 lowered it from 0.0053.

## Browser check

In the in-app browser: `manifest.json`, `tickers.json`, `fees.json`, `tax.json` and `h/S000002848.json` all
answer 200 and parse, with `access-control-allow-origin: *`, `content-encoding: gzip` and
`cache-control: max-age=600`. No console errors.

## Size

- The site: 529.9 MB in 13,998 files (the Pages bundle is 141 MB compressed).
- Largest file: `fees.json`, 8,286,510 bytes (714 KB as served, gzip). Next: `tickers.json` 3,474,739 bytes
  (588 KB gzip) and `tax.json` 1,140,370 bytes (311 KB gzip). Largest holdings file: `h/S000032925.json`,
  373,206 bytes.
- A page that loads the three lookup files downloads about 1.6 MB compressed once, then one `h/` file per fund.

## The runs it took

| Run | Result | What it showed |
|---|---|---|
| 50520020058 | failed in 30 s | a test assumed `GITHUB_RUN_NUMBER` was unset; fixed |
| 50520584802 | published, 12 FAIL | old fee months missing (quarter and year files), bulk-coded funds of funds not looked through, a holiday read as an outage, identifiers in ticker fields dropping whole funds, publish taking 3 h 43 min; all fixed |
| 50558039914 | published, 6 FAIL | fee months skipped by the first run were never revisited; fixed with a fee loader version |
| 50564869412 | failed in publish | one filed 5-year return of -100% divided by zero in the tax cost ratio; fixed (impossible or implausible ratios are unknown) |
| 50570099728 | published, 0 FAIL | this check |

Step times on the last run: tickers 5 s, catch_up 216 s, fees 1 s, identify 23 s, classify 43 s, fresh 22 min,
yields 0 s, publish 9 min; 37 minutes in all. A run that reloads the fee data sets adds about 9 minutes.

## Known and accepted

- **OpenFIGI backlog 79.** These identifiers get an error answer from OpenFIGI on every try and may never map.
  They hold no fund's size & style back unless VTI or VXUS holds one; a warning shows after 7 days if so.
- **N-PORT daily catch-up through 2026-11-20.** Each run reads 10 weekdays of new filings (by design), so the
  library reaches the present (two days back) in about three more daily runs.
- **Tax cost ratio band.** A ratio outside -0.01 to 0.25, or from a return at or below -100%, is left out as
  unknown: 33 of 25,791 pairs on this run, all filer unit mistakes or tagging errors.
- **Five malformed ticker keys** in `tickers.json`: four bracketed codes and `N/A`. An importer must not match a
  row that reads `N/A`; to be cleaned at the source in a later fix.
