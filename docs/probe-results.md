# Source probe results

GitHub Actions run 50496741080, attempt 2 (probe workflow, branch `fund-library-plan`, 2026-12-19,
ubuntu-latest, Python 3.12), with `SEC_USER_AGENT` = tool name + contact email (stored as a repo secret).

| Source | What | HTTP | ms | Bytes | Note |
|---|---|---|---|---|---|
| SEC | submissions (Apple) | 200 | 108 | 49573 | |
| SEC | mutual fund tickers | 200 | 178 | 1239447 | |
| SEC | N-PORT primary_doc.xml | 200 | 66 | 454800 | |
| SEC | N-PORT bulk zip HEAD | 200 | 254 | 462371568 | type application/octet-stream |
| SEC | N-PORT bulk zip range (last 64 KB) | 206 | 336 | 65536 | expect 206 |
| SEC | risk/return data set HEAD | 200 | 231 | 11021576 | type application/octet-stream |
| SEC | daily index 2026 Q4 | 200 | 43 | 43364 | |
| TickerInside | fund ARTY | 200 | 260 | 5830 | |
| OpenFIGI | map ISIN (Apple) | 200 | 185 | 77796 | no key |
| GLEIF | LEI record (Apple) | 200 | 925 | 3425 | |
| Wikidata | SPARQL ISIN lookup | 200 | 3766 | 193 | |
| Tiingo | daily meta VTI | - | 0 | - | skipped, no key |

Every SEC row answers, and the range request returns 206. TickerInside, OpenFIGI (without a key), GLEIF
and Wikidata answer 200 from GitHub's servers.

Note: the first attempt of this run (before the secret held a contact email) returned 403 on every SEC row,
which showed that SEC needs a contact email in the User-Agent.
