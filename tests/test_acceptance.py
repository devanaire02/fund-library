"""scripts/acceptance.py against a small fake site in tmp_path. No network."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("acceptance", ROOT / "scripts" / "acceptance.py")
acc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acc)


def _pos(n, tag="P", with_ss=True):
    out = []
    for i in range(n):
        row = {"k": f"X:{tag}{i}", "n": f"Co {i}", "t": f"{tag}{i}"[:6], "a": "stock", "p": 0.01}
        if with_ss:
            row["ss"] = "LG"
        out.append(row)
    return out


SECTOR = {"technology": 0.99, "not_classified": 0.01}
AMZN = {"k": "ZXTILKJKG63JELOEG630", "n": "Amazon.com Inc", "t": "AMZN", "a": "stock", "p": 0.03}
AAPL_KEY, NVDA_KEY = "HWUPKR0MPOU8FGXBT394", "549300S4KLFTLO7GSQ80"
GOOGL = {"k": "5493006MHB84DD0ZWV18", "n": "Alphabet Inc", "t": "GOOGL", "a": "stock", "p": 0.04}


def make_site(root: Path, mutate=None) -> Path:
    """A site where every row of the acceptance list passes."""
    manifest = {"schema": 1, "version": "2026-12-20.1", "built": "2026-12-20T09:58:12Z",
                "sources": {"sec_nport": {"ok": True}, "sec_rr": {"ok": True}, "tickerinside": {"ok": True},
                            "openfigi": {"ok": True, "backlog": 0}, "gleif": {"ok": True}, "wikidata": {"ok": True},
                            "tiingo": {"ok": True},
                            "sec_facts": {"ok": True, "month": "2026-09"}},
                "counts": {"tickers": 1, "funds": 1, "fees": 1, "securities": 1, "dropped": 0}}
    tickers, fees, docs = {}, {}, {}
    vti_series = "S000002848"
    tickers["VTI"] = {"s": vti_series, "c": "C000007800", "k": "etf", "n": "Fund VTI"}
    docs[vti_series] = {"s": vti_series, "src": "sec_nport", "partial": False, "fof": [], "pos": _pos(30, tag="V"),
                        "x": {"ss": {"LG": 1.0, "not_classified": 0.0}, "sector": SECTOR}, "alt": None}
    docs[vti_series]["pos"] += [dict(AMZN, ss="LG"), dict(GOOGL)]
    docs[vti_series]["pos"] += [{"k": f"X:{t}", "n": t, "t": t, "a": "stock", "p": 0.01, "ss": min(places)}
                                for t, places in acc.STYLE_PLACES.items() if t != "AMZN"]
    for i, (t, want) in enumerate(acc.SPEC.items()):
        series = vti_series if want.get("same_as") else f"S9{i:08d}"
        tickers[t] = {"s": series, "c": f"C9{i:08d}", "k": "etf", "n": f"Fund {t}"}
        fee = {"g": want.get("gross", want.get("net")), "n": want.get("net"), "fl": want.get("fl"), "src": "sec_rr"}
        if want.get("net") is not None or want.get("gross") is not None:
            fees[tickers[t]["c"]] = fee
        if series not in docs:
            n = want.get("count") or 20
            pos = _pos(n, tag=f"T{i}")
            doc = {"s": series, "src": "sec_nport", "partial": bool(want.get("partial")), "fof": [], "pos": pos,
                   "x": {"ss": {"LG": 1.0, "not_classified": 0.0}, "sector": SECTOR}, "alt": None}
            if t == "IVV":                     # Alphabet's two share classes merge into one row, shown as GOOGL
                doc["pos"] += [dict(AMZN), dict(GOOGL)]
            if want.get("fof"):
                doc["fof"] = [{"s": f"S8{j:08d}", "w": 0.25} for j in range(want["fof"])]
                doc["pos"].append({"k": "X:AAPL", "n": "Apple Inc", "t": "AAPL", "a": "stock", "p": 0.02, "via": "S800000000"})
            docs[series] = doc
    voo_series = "S000002839"                  # the stock check reads VOO's h/ file for the keys AAPL and NVDA carry
    tickers["VOO"] = {"s": voo_series, "c": "C000007773", "k": "etf", "n": "Fund VOO"}
    docs[voo_series] = {"s": voo_series, "src": "sec_nport", "partial": False, "fof": [], "pos": _pos(20, tag="O") + [
        {"k": AAPL_KEY, "n": "Apple Inc", "t": "AAPL", "a": "stock", "p": 0.07},
        {"k": NVDA_KEY, "n": "NVIDIA Corp", "t": "NVDA", "a": "stock", "p": 0.07}],
        "x": {"ss": {"LG": 1.0, "not_classified": 0.0}, "sector": SECTOR}, "alt": None}
    stocks = {"AAPL": {"k": AAPL_KEY, "n": "Apple Inc", "c": "US", "sec": "technology", "sz": "L", "ss": "LG"},
              "NVDA": {"k": NVDA_KEY, "n": "NVIDIA Corp", "c": "US", "sec": "technology"}}
    docs[vti_series]["pos"] += [{"k": f"X:{t}", "n": t, "t": t, "a": "stock", "p": 0.01, "sec": sec}
                                for t, sec in acc.SECTOR_PLACES["VTI"].items()]
    vt_series = "S000002891"                   # the sector check reads VT's h/ file for two non-U.S. companies
    tickers["VT"] = {"s": vt_series, "c": "C000007922", "k": "etf", "n": "Fund VT"}
    docs[vt_series] = {"s": vt_series, "src": "sec_nport", "partial": False, "fof": [], "pos": [
        {"k": f"X:{t}", "n": t, "t": t, "a": "stock", "p": 0.01, "sec": sec} for t, sec in acc.SECTOR_PLACES["VT"].items()],
        "x": {"sector": SECTOR}, "alt": None}
    regions = {f"{chr(65 + i // 26)}{chr(65 + i % 26)}": "europe_developed" for i in range(60)}
    state = {"manifest": manifest, "tickers": tickers, "fees": fees, "docs": docs, "stocks": stocks, "regions": regions}
    if mutate:
        mutate(state)
    (root / "h").mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps(state["manifest"]))
    (root / "tickers.json").write_text(json.dumps(state["tickers"]))
    (root / "fees.json").write_text(json.dumps(state["fees"]))
    (root / "tax.json").write_text("{}")
    if state["stocks"] is not None:
        (root / "stocks.json").write_text(json.dumps(state["stocks"]))
    if state["regions"] is not None:
        (root / "regions.json").write_text(json.dumps(state["regions"]))
    for s, d in state["docs"].items():
        (root / "h" / f"{s}.json").write_text(json.dumps(d))
    return root


def run(root, capsys):
    code = acc.main(["--base", str(root)])
    return code, capsys.readouterr().out


def test_all_ok_site_exits_zero(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    assert not any(l.startswith("FAIL") for l in out.splitlines()) and "OK" in out


def test_fee_outside_tolerance_fails(tmp_path, capsys):
    def m(s):
        s["fees"][s["tickers"]["AIS"]["c"]]["n"] = 0.0075 + 0.0001
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "AIS" in l for l in out.splitlines())


def test_fee_inside_tolerance_ok(tmp_path, capsys):
    def m(s):
        s["fees"][s["tickers"]["AIS"]["c"]]["n"] = 0.0075 + 0.00004
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 0, out


def test_missing_fee_is_a_fail_not_zero(tmp_path, capsys):
    def m(s):
        s["fees"][s["tickers"]["FXAIX"]["c"]]["n"] = None
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    line = next(l for l in out.splitlines() if "FXAIX" in l and l.startswith("FAIL"))
    assert code == 1 and "missing" in line


def test_missing_fee_row_is_a_fail(tmp_path, capsys):
    def m(s):
        del s["fees"][s["tickers"]["SPY"]["c"]]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "SPY" in l and "missing" in l for l in out.splitlines())


def test_dropped_count_fails(tmp_path, capsys):
    def m(s):
        s["manifest"]["counts"]["dropped"] = 3
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "dropped" in l and "3" in l for l in out.splitlines())


def test_source_not_ok_fails(tmp_path, capsys):
    def m(s):
        s["manifest"]["sources"]["gleif"]["ok"] = False
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "gleif" in l for l in out.splitlines())


def test_skipped_source_is_a_note(tmp_path, capsys):
    def m(s):
        s["manifest"]["sources"]["tiingo"] = {"ok": False, "skipped": "no key"}
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    assert any(l.startswith("NOTE") and "tiingo" in l and "no key" in l for l in out.splitlines())


def test_count_within_and_outside_15_percent(tmp_path, capsys):
    want = acc.SPEC["VADAX"]["count"]
    make_site(tmp_path, lambda s: _set_count(s, "VADAX", int(want * 1.14)))
    assert run(tmp_path, capsys)[0] == 0
    other = tmp_path / "b"
    other.mkdir()
    make_site(other, lambda s: _set_count(s, "VADAX", int(want * 1.2)))
    code, out = run(other, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "VADAX" in l for l in out.splitlines())


def _set_count(s, ticker, n):
    series = s["tickers"][ticker]["s"]
    s["docs"][series]["pos"] = _pos(n, tag="Z")


def test_looked_through_rows_are_not_counted(tmp_path, capsys):
    def m(s):
        series = s["tickers"]["SPY"]["s"]
        for p in _pos(900, tag="V"):
            p["via"] = "S800000001"
            s["docs"][series]["pos"].append(p)
    make_site(tmp_path, m)
    assert run(tmp_path, capsys)[0] == 0


def test_partial_flag_checked(tmp_path, capsys):
    def m(s):
        s["docs"][s["tickers"]["GFIRX"]["s"]]["partial"] = False
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "GFIRX" in l for l in out.splitlines())


def test_front_load_checked(tmp_path, capsys):
    def m(s):
        s["fees"][s["tickers"]["AGTHX"]["c"]]["fl"] = None
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "AGTHX" in l and "fl" in l for l in out.splitlines())


def test_vtsax_must_share_vti_file(tmp_path, capsys):
    def m(s):
        s["tickers"]["VTSAX"]["s"] = "S000000001"
        s["docs"]["S000000001"] = s["docs"][s["tickers"]["VTI"]["s"]]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "VTSAX" in l for l in out.splitlines())


def test_vfifx_needs_four_funds_and_apple_via(tmp_path, capsys):
    def m(s):
        doc = s["docs"][s["tickers"]["VFIFX"]["s"]]
        doc["fof"] = doc["fof"][:3]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "VFIFX" in l for l in out.splitlines())

    other = tmp_path / "b"
    other.mkdir()

    def m2(s):
        for p in s["docs"][s["tickers"]["VFIFX"]["s"]]["pos"]:
            p.pop("via", None)
    make_site(other, m2)
    code, out = run(other, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "VFIFX" in l and "Apple" in l for l in out.splitlines())


def test_arty_alt_set_is_ok_and_noted(tmp_path, capsys):
    def m(s):
        doc = s["docs"][s["tickers"]["ARTY"]["s"]]
        doc["src"] = "tickerinside"
        doc["alt"] = {"asof": "2026-09-30", "src": "sec_nport"}
        doc["pos"] = _pos(80, tag="A")
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 0, out


def test_arty_sec_count_off_fails(tmp_path, capsys):
    make_site(tmp_path, lambda s: _set_count(s, "ARTY", 120))
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "ARTY" in l for l in out.splitlines())


def test_opocx_missing_is_a_note(tmp_path, capsys):
    def m(s):
        del s["tickers"]["OPOCX"]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    assert any(l.startswith("NOTE") and "OPOCX" in l and "MISSING (see docs/acceptance.md)" in l for l in out.splitlines())


def test_unknown_ticker_other_than_opocx_fails(tmp_path, capsys):
    def m(s):
        del s["tickers"]["SPY"]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "SPY" in l for l in out.splitlines())


def test_style_share_note_while_waiting_and_fail_when_not(tmp_path, capsys):
    def waiting(s):
        s["manifest"]["sources"]["sec_facts"]["waiting"] = "2026-12"
        s["docs"][s["tickers"]["VTI"]["s"]]["x"]["ss"] = {"LG": 0.1, "not_classified": 0.9}
    make_site(tmp_path, waiting)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    assert any(l.startswith("NOTE") and "sec_facts" in l and "waiting" in l for l in out.splitlines())
    assert any(l.startswith("NOTE") and "size" in l.lower() and "10.0%" in l for l in out.splitlines())

    other = tmp_path / "b"
    other.mkdir()

    def low(s):
        s["docs"][s["tickers"]["VTI"]["s"]]["x"]["ss"] = {"LG": 0.5, "not_classified": 0.5}
    make_site(other, low)
    code, out = run(other, capsys)
    assert code == 1 and any(l.startswith("FAIL") and "size" in l.lower() for l in out.splitlines())


def test_local_dir_reports_total_and_largest(tmp_path, capsys):
    make_site(tmp_path)
    _, out = run(tmp_path, capsys)
    assert "total site size" in out and "largest file" in out


def test_missing_site_file_fails_cleanly(tmp_path, capsys):
    code = acc.main(["--base", str(tmp_path / "nothing")])
    out = capsys.readouterr().out
    assert code == 1 and "FAIL" in out


# ---- sector coverage and one key per company (live fix 4) ----------------------------------

def _doc(s, ticker):
    return s["docs"][s["tickers"][ticker]["s"]]


def fails(out, *words):
    return [l for l in out.splitlines() if l.startswith("FAIL") and all(w in l for w in words)]


def test_spec_checks_sector_coverage_and_same_keys():
    assert acc.SPEC["IVV"]["sector_nc"] == 0.02 and acc.SPEC["SPY"]["sector_nc"] == 0.02
    assert ("VTSAX", ("AMZN",), "IVV", "AMZN") in acc.SAME_KEY
    assert ("VTSAX", ("GOOGL", "GOOG"), "IVV", "GOOG") in acc.SAME_KEY


def test_sector_coverage_rows_are_ok(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    for t in ("IVV", "SPY"):
        assert any(l.startswith("OK") and t in l and "not classified" in l and "1.0%" in l for l in out.splitlines()), out


@pytest.mark.parametrize("ticker", ["IVV", "SPY"])
def test_sector_not_classified_above_two_percent_fails(tmp_path, capsys, ticker):
    make_site(tmp_path, lambda s: _doc(s, ticker)["x"].update(sector={"technology": 0.9, "not_classified": 0.1}))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, ticker, "not classified", "10.0%")


def test_sector_not_classified_missing_is_a_fail_not_zero(tmp_path, capsys):
    make_site(tmp_path, lambda s: _doc(s, "IVV")["x"].pop("sector"))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "IVV", "not classified", "missing")


def test_same_key_rows_are_ok(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    rows = [l for l in out.splitlines() if l.startswith("OK") and "IVV" in l and "same company key as VTSAX" in l]
    assert len(rows) == 2, out


def test_a_company_under_another_key_fails(tmp_path, capsys):
    def m(s):
        for p in _doc(s, "IVV")["pos"]:
            if p.get("t") == "AMZN":
                p["k"] = "N:AMAZON COM"
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "IVV", "AMZN", "another key")


def test_an_unmatched_ticker_line_fails(tmp_path, capsys):
    def m(s):
        _doc(s, "IVV")["pos"].append({"n": "GOOG", "t": "GOOG", "k": "T:GOOG", "a": "stock", "p": 0.02})
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "IVV", "GOOG", "unmatched")


def test_goog_must_land_on_alphabets_key(tmp_path, capsys):
    def m(s):
        doc = _doc(s, "IVV")
        doc["pos"] = [p for p in doc["pos"] if p.get("t") != "GOOGL"]
        doc["pos"].append({"k": "N:ALPHABET", "n": "Alphabet Inc", "t": "GOOG", "a": "stock", "p": 0.02})
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "IVV", "GOOG", "another key")

    other = tmp_path / "b"
    other.mkdir()
    make_site(other, lambda s: _doc(s, "IVV").update(pos=[p for p in _doc(s, "IVV")["pos"] if p.get("t") != "GOOGL"]))
    code, out = run(other, capsys)
    assert code == 1 and fails(out, "IVV", "GOOG", "absent")


def test_a_reference_company_missing_or_split_fails(tmp_path, capsys):
    make_site(tmp_path, lambda s: _doc(s, "VTI").update(pos=[p for p in _doc(s, "VTI")["pos"] if p.get("t") != "AMZN"]))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "IVV", "AMZN", "missing in VTSAX")

    other = tmp_path / "b"
    other.mkdir()
    make_site(other, lambda s: _doc(s, "VTI")["pos"].append({"k": "N:ALPHABET", "n": "Alphabet Inc Class C", "t": "GOOG",
                                                               "a": "stock", "p": 0.01}))
    code, out = run(other, capsys)
    assert code == 1 and fails(out, "IVV", "GOOG", "2 keys in VTSAX")


def test_goog_fails_while_alphabets_googl_row_is_there(tmp_path, capsys):
    """Alphabet's own row (shown as GOOGL) must not let a GOOG line that missed it pass."""
    make_site(tmp_path, lambda s: _doc(s, "IVV")["pos"].append({"k": "T:GOOG", "n": "GOOG", "t": "GOOG", "a": "stock",
                                                                  "p": 0.02}))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "IVV", "GOOG", "unmatched")

    other = tmp_path / "b"
    other.mkdir()
    make_site(other, lambda s: _doc(s, "IVV")["pos"].append({"k": "N:ALPHABET C", "n": "Alphabet Inc Class C", "t": "GOOG",
                                                               "a": "stock", "p": 0.02}))
    code, out = run(other, capsys)
    assert code == 1 and fails(out, "IVV", "GOOG", "another key")


# ---- stocks.json: a stock carries the key the funds give its company ----------------------------

def test_spec_checks_stocks():
    assert acc.STOCKS_FUND == "VOO" and acc.STOCKS_TICKERS == ("AAPL", "NVDA") and acc.STOCKS_MAX_BYTES == 3_000_000


def test_stocks_rows_are_ok(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    for t in ("AAPL", "NVDA"):
        assert any(l.startswith("OK") and t in l and "stocks.json" in l for l in out.splitlines()), out
    assert any(l.startswith("OK") and "stocks.json" in l and "bytes" in l for l in out.splitlines()), out


@pytest.mark.parametrize("ticker", ["AAPL", "NVDA"])
def test_a_stock_under_another_key_than_the_funds_fails(tmp_path, capsys, ticker):
    def m(s):
        s["stocks"][ticker]["k"] = "N:" + ticker
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, ticker, "stocks.json", "another key") and "N:" + ticker not in out


def test_a_stock_missing_from_stocks_json_fails(tmp_path, capsys):
    make_site(tmp_path, lambda s: s["stocks"].pop("NVDA"))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "NVDA", "stocks.json", "missing")


def test_a_stock_with_no_key_fails(tmp_path, capsys):
    make_site(tmp_path, lambda s: s["stocks"]["AAPL"].pop("k"))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "AAPL", "stocks.json", "missing")


def test_a_stock_the_fund_does_not_hold_fails(tmp_path, capsys):
    def m(s):
        s["docs"][s["tickers"]["VOO"]["s"]]["pos"] = [p for p in s["docs"][s["tickers"]["VOO"]["s"]]["pos"] if p.get("t") != "AAPL"]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "AAPL", "VOO")


def test_a_stock_the_fund_holds_under_two_keys_fails(tmp_path, capsys):
    def m(s):
        s["docs"][s["tickers"]["VOO"]["s"]]["pos"].append({"k": "N:APPLE", "n": "Apple", "t": "AAPL", "a": "stock", "p": 0.01})
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "AAPL", "VOO", "2 keys")


def test_a_looked_through_row_is_not_the_funds_own_holding(tmp_path, capsys):
    def m(s):
        for p in s["docs"][s["tickers"]["VOO"]["s"]]["pos"]:
            if p.get("t") == "AAPL":
                p["via"] = "S800000000"
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "AAPL", "VOO")


def test_stocks_json_over_three_million_bytes_fails(tmp_path, capsys):
    def m(s):
        s["stocks"]["ZZZZ"] = {"k": "N:ZZZZ", "n": "x" * 3_000_000}
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "stocks.json", "bytes")


def test_stocks_json_just_under_the_limit_is_ok(tmp_path, capsys):
    def m(s):
        s["stocks"]["ZZZZ"] = {"k": "N:ZZZZ", "n": "x" * 2_900_000}
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 0, out


def test_a_missing_stocks_json_fails_cleanly(tmp_path, capsys):
    make_site(tmp_path, lambda s: s.update(stocks=None))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "stocks.json")


def test_stocks_checks_never_print_a_key(tmp_path, capsys):
    make_site(tmp_path)
    _, out = run(tmp_path, capsys)
    assert AAPL_KEY not in out and NVDA_KEY not in out


# ---- where well-known companies sit on the size & style grid ------------------------------

def _vti_row(s, ticker):
    return next(p for p in _doc(s, "VTI")["pos"] if p.get("t") == ticker)


def test_spec_checks_style_places():
    assert acc.STYLE_PLACES["NVDA"] == {"LG"} and acc.STYLE_PLACES["CVX"] == {"LV"}
    assert acc.STYLE_PLACES["COST"] == {"LB", "LG"} and len(acc.STYLE_PLACES) == 15


def test_style_places_rows_are_ok(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    for t in acc.STYLE_PLACES:
        assert any(l.startswith("OK") and l.split()[1] == t and "size & style" in l for l in out.splitlines()), t


def test_a_company_in_the_wrong_cell_fails(tmp_path, capsys):
    make_site(tmp_path, lambda s: _vti_row(s, "COST").update(ss="LV"))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "COST", "LB or LG", "LV")


def test_a_company_missing_from_vti_or_with_no_cell_fails(tmp_path, capsys):
    def m(s):
        _doc(s, "VTI")["pos"] = [p for p in _doc(s, "VTI")["pos"] if p.get("t") != "NVDA"]
        _vti_row(s, "VZ").pop("ss")
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "NVDA", "size & style", "missing") and fails(out, "VZ", "size & style", "missing")


def test_style_places_are_notes_while_the_style_step_waits(tmp_path, capsys):
    def m(s):
        s["manifest"]["sources"]["sec_facts"]["waiting"] = "2026-12"
        _vti_row(s, "COST").update(ss="LV")
        _doc(s, "VTI")["pos"] = [p for p in _doc(s, "VTI")["pos"] if p.get("t") != "NVDA"]
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    notes = [l for l in out.splitlines() if l.startswith("NOTE") and "size & style" in l and "sec_facts waiting" in l]
    assert sorted(l.split()[1] for l in notes) == ["COST", "NVDA"], out
    assert any(l.startswith("OK") and l.split()[1] == "CVX" for l in out.splitlines())     # a right cell still reads OK


# ---- reviewed sectors, and the published country-to-region file ---------------------------------

def test_spec_checks_sector_places_and_regions():
    assert acc.SECTOR_PLACES == {
        "VTI": {"BRK/B": "financials", "TMO": "healthcare", "LRCX": "technology", "WMB": "energy", "HUM": "healthcare"},
        "VT": {"ASMLF": "technology", "BABAF": "consumer_cyclical"}}
    assert acc.REGIONS_MIN == 60


def test_sector_places_rows_are_ok(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    for places in acc.SECTOR_PLACES.values():
        for t, sec in places.items():
            assert any(l.startswith("OK") and l.split()[1] == t and f"sector {sec}" in l for l in out.splitlines()), t


@pytest.mark.parametrize("fund, ticker", [("VTI", "BRK/B"), ("VT", "BABAF")])
def test_a_wrong_sector_fails(tmp_path, capsys, fund, ticker):
    def m(s):
        next(p for p in _doc(s, fund)["pos"] if p.get("t") == ticker)["sec"] = "materials"
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, ticker, "materials")


def test_a_sector_check_ticker_or_sector_missing_fails(tmp_path, capsys):
    def m(s):
        _doc(s, "VTI")["pos"] = [p for p in _doc(s, "VTI")["pos"] if p.get("t") != "TMO"]
        next(p for p in _doc(s, "VT")["pos"] if p.get("t") == "ASMLF").pop("sec")
    make_site(tmp_path, m)
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "TMO", "missing (not in VTI)") and fails(out, "ASMLF", "missing")


def test_regions_row_is_ok(tmp_path, capsys):
    make_site(tmp_path)
    code, out = run(tmp_path, capsys)
    assert code == 0, out
    assert any(l.startswith("OK") and "regions" in l and "60 countries" in l for l in out.splitlines()), out


def test_a_missing_regions_file_fails_cleanly(tmp_path, capsys):
    make_site(tmp_path, lambda s: s.update(regions=None))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "regions.json")


def test_a_short_regions_file_fails(tmp_path, capsys):
    make_site(tmp_path, lambda s: s["regions"].pop("AA"))
    code, out = run(tmp_path, capsys)
    assert code == 1 and fails(out, "regions", "59 countries")
