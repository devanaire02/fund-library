"""Capture real, trimmed data samples into tests/fixtures/. Run on a local machine.

    SEC_USER_AGENT='<tool name> <contact>' .venv/bin/python scripts/capture_fixtures.py [step ...]

Steps are independent; a failed step is reported and the rest still run.
Fixtures are real data, trimmed, each under 2 MB. Never invents data.
"""
from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from pipeline import net  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
MAX_BYTES = 2_000_000


def _write(name: str, obj) -> None:
    FIX.mkdir(parents=True, exist_ok=True)
    path = FIX / name
    path.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    size = path.stat().st_size
    assert size < MAX_BYTES, f"{name} is {size} bytes"
    print(f"  wrote {name} ({size:,} bytes)")


def tickerinside() -> None:
    """Real TickerInside fund files; holdings cut to 25, weekly series cut to 8."""
    for ticker in ("ARTY", "VTI"):
        d = net.get_json(f"https://tickerinside.com/api/v1/fund/{ticker}.json")
        d["holdings"] = dict(list(d["holdings"].items())[:25])
        d["weekly"] = d["weekly"][:8]
        _write(f"tickerinside_{ticker.lower()}.json", d)


def openfigi() -> None:
    jobs = [{"idType": "ID_ISIN", "idValue": "US0378331005"},      # Apple
            {"idType": "ID_ISIN", "idValue": "US02079K3059"}]      # Alphabet class A
    _write("openfigi_aapl_googl.json", net.post_json("https://api.openfigi.com/v3/mapping", jobs))


def gleif() -> None:
    _write("gleif_apple.json", net.get_json("https://api.gleif.org/api/v1/lei-records/HWUPKR0MPOU8FGXBT394"))


def wikidata() -> None:
    q = ('SELECT ?c ?cLabel ?ind ?indLabel WHERE { ?c wdt:P946 "JP3633400001"; wdt:P452 ?ind . '
         'SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }')
    url = "https://query.wikidata.org/sparql?format=json&query=" + urllib.parse.quote(q)
    _write("wikidata_toyota.json", net.get_json(url))


# Steps that need SEC (company tickers, N-PORT XML, bulk TSVs, risk/return rows,
# XBRL, companyfacts, daily index) are not here yet: SEC answers 403 to the
# current User-Agent (no contact email). See docs/probe-results.md.
STEPS = {"tickerinside": tickerinside, "openfigi": openfigi, "gleif": gleif, "wikidata": wikidata}


def main(argv: list[str]) -> int:
    failed = []
    for name in argv or STEPS:
        print(name)
        try:
            STEPS[name]()
        except Exception as e:
            failed.append(name)
            print(f"  FAILED: {type(e).__name__}: {e}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
