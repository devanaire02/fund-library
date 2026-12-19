# Source probe results

GitHub Actions run 50496741080 (probe workflow, branch `fund-library-plan`, 2026-12-19, ubuntu-latest, Python 3.12).
The same SEC 403s came back from the Mac.

| Source | What | HTTP | ms | Bytes | Note |
|---|---|---|---|---|---|
| SEC | submissions (Apple) | 403 | 105 | - | rejected |
| SEC | mutual fund tickers | 403 | 143 | - | rejected |
| SEC | N-PORT primary_doc.xml | 403 | 164 | - | rejected |
| SEC | N-PORT bulk zip HEAD | 403 | 161 | - | rejected |
| SEC | N-PORT bulk zip range (last 64 KB) | 403 | 252 | - | expect 206 (not 206) |
| SEC | risk/return data set HEAD | 403 | 140 | - | rejected |
| SEC | daily index 2026 Q4 | 403 | 218 | - | rejected |
| TickerInside | fund ARTY | 200 | 597 | 5830 |  |
| OpenFIGI | map ISIN (Apple) | 200 | 301 | 77796 | no key |
| GLEIF | LEI record (Apple) | 200 | 784 | 3425 |  |
| Wikidata | SPARQL ISIN lookup | 200 | 145 | 193 |  |
| Tiingo | daily meta VTI | - | 0 | - | skipped, no key |

## Reading

Every SEC row is 403 with SEC's "Your Request Originates from an Undeclared Automated Tool" page. The
User-Agent in use is `AAI-Fund-Library/1.0 (+https://github.com/devanaire02/fund-library)`, which has a URL but
no contact email. SEC's fair-access rule asks for a name and an email address. Decision for the owner: which
contact address goes into the `SEC_USER_AGENT` secret (and the local shell). Nothing else in the plan can be
tested against SEC until then. TickerInside, OpenFIGI (no key), GLEIF and Wikidata all answer 200.
