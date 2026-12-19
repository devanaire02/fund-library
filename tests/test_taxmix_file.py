import json
import re
from pathlib import Path

DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ROOT = Path(__file__).resolve().parent.parent


def test_taxmix_entries_are_sourced():
    funds = json.loads((ROOT / "data" / "taxmix.json").read_text())["funds"]
    assert len(funds) >= 50
    for t, e in funds.items():
        assert e["src"].startswith("https://") and DATE.match(e["checked"]) and e["year"] == 2025
        for f in ("qdi", "s199a", "ftc_pct", "ltcg", "stcg"):
            if f in e:
                assert 0 <= e[f] <= 1, (t, f)
