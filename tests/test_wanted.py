import pytest

from pipeline import build, net, store, wanted
from tests.test_build import stub_network_steps, workdir  # noqa: F401  (workdir is a fixture)
from pipeline.wanted import explain, fetch_wanted, summary

IN_LIB, TI_ONLY, NOT_FOUND = ("Now in the library", "TickerInside has its holdings; no SEC filing yet",
                              "Not found: needs a hand entry in data/overrides.json")
TOKEN = "tok-secret-123"
URL = "https://lookups.example.workers.dev"


def test_explain_gives_each_reason():
    rows = explain(["VTI", "NEWETF", "NOPE"], {"VTI"}, lambda t: t == "NEWETF")
    assert rows == [("VTI", IN_LIB), ("NEWETF", TI_ONLY), ("NOPE", NOT_FOUND)]


def test_explain_orders_dedupes_and_validates():
    seen = []
    rows = explain(["zzz", "ZZZ", "bad ticker", "", "-X", "ABCDEFGHIJK", "BRK.B"], {"BRK.B"},
                   lambda t: seen.append(t) or False)
    assert rows == [("ZZZ", NOT_FOUND), ("BRK.B", IN_LIB)]
    assert seen == ["ZZZ"]


def test_explain_checks_tickerinside_at_most_twenty_times():
    names = [f"T{i:02d}" for i in range(25)]
    calls = []
    rows = explain(names + ["INLIB"], {"INLIB"}, lambda t: calls.append(t) or False)
    assert len(calls) == 20 and calls == names[:20]
    assert ("INLIB", IN_LIB) in rows              # library hits cost nothing, even past the cap
    assert [t for t, _ in rows] == names[:20] + ["INLIB"]


def test_explain_leaves_out_a_ticker_that_could_not_be_checked():
    def ti(t):
        if t == "BAD":
            raise net.FetchError(500, "u")
        return t == "OK"
    rows = explain(["BAD", "OK", "NO"], set(), ti)
    assert rows == [("OK", TI_ONLY), ("NO", NOT_FOUND)]


def test_summary_is_a_table():
    s = summary([("ABCDX", IN_LIB)])
    assert s.startswith("| Ticker | What happened |")
    assert "| ABCDX | Now in the library |" in s


def test_fetch_wanted_sends_the_token_and_returns_tickers():
    got = {}

    def get(url, **kw):
        got.update(url=url, **kw)
        return {"tickers": [{"t": "AAA", "n": 2}, {"t": "BBB"}]}
    assert fetch_wanted(URL + "/", TOKEN, get=get) == ["AAA", "BBB"]
    assert got["url"] == URL + "/wanted"
    assert got["headers"] == {"Authorization": f"Bearer {TOKEN}"}


def test_fetch_wanted_rejects_a_bad_shape():
    with pytest.raises(ValueError):
        fetch_wanted(URL, TOKEN, get=lambda *a, **k: {"nope": 1})


@pytest.fixture
def conn():
    c = store.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def workdir_conn(tmp_path, built_db_path):
    import shutil
    dest = tmp_path / "lib.db"
    shutil.copy(built_db_path, dest)
    c = store.connect(str(dest))
    yield c
    c.close()


def test_run_without_settings_is_silent(tmp_path, monkeypatch, capsys, conn):
    summ = tmp_path / "s.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summ))
    monkeypatch.setattr(net, "get_json", lambda *a, **k: pytest.fail("network used"))
    for env in ({}, {"LOOKUPS_URL": URL}, {"WANTED_TOKEN": TOKEN}, {"LOOKUPS_URL": "", "WANTED_TOKEN": TOKEN},
                {"LOOKUPS_URL": URL, "WANTED_TOKEN": " "}):
        assert wanted.run(conn, env) is None
    assert capsys.readouterr().out == "" and not summ.exists()


def test_run_never_raises_and_hides_the_token(monkeypatch, capsys, conn):
    def boom(url, **kw):
        raise RuntimeError(f"boom {kw.get('headers')} {url}")
    monkeypatch.setattr(net, "get_json", boom)
    assert wanted.run(conn, {"LOOKUPS_URL": URL, "WANTED_TOKEN": TOKEN}) is None
    out = capsys.readouterr().out
    assert "::warning::wanted" in out
    assert TOKEN not in out


def test_run_empty_list_writes_one_line(tmp_path, monkeypatch, conn):
    summ = tmp_path / "s.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summ))
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {"tickers": []})
    wanted.run(conn, {"LOOKUPS_URL": URL, "WANTED_TOKEN": TOKEN})
    assert summ.read_text().strip() == "No tickers asked for since the last run."


def test_run_writes_the_table_with_the_library_index(tmp_path, monkeypatch, workdir_conn):
    summ = tmp_path / "s.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summ))
    known = next(iter(workdir_conn.execute("SELECT ticker FROM tickers LIMIT 1")))[0]
    monkeypatch.setattr(net, "get_json", lambda url, **k: (
        {"tickers": [{"t": known}, {"t": "NEWETF"}, {"t": "NOPE"}, {"t": "FLAKY"}]} if url.endswith("/wanted") else
        (_ for _ in ()).throw(net.FetchError(404, url)) if "nope" in url else
        (_ for _ in ()).throw(net.FetchError(503, url)) if "flaky" in url else {"name": "x"}))
    wanted.run(workdir_conn, {"LOOKUPS_URL": URL, "WANTED_TOKEN": TOKEN})
    text = summ.read_text()
    assert f"| {known} | {IN_LIB} |" in text
    assert f"| NEWETF | {TI_ONLY} |" in text
    assert f"| NOPE | {NOT_FOUND} |" in text
    assert "FLAKY" not in text
    assert "1 ticker couldn't be checked this run" in text
    assert TOKEN not in text


def test_run_prints_when_there_is_no_step_summary(monkeypatch, capsys, conn):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(net, "get_json", lambda *a, **k: {"tickers": []})
    wanted.run(conn, {"LOOKUPS_URL": URL, "WANTED_TOKEN": TOKEN})
    assert "No tickers asked for since the last run." in capsys.readouterr().out


def test_build_calls_wanted_last_and_survives_its_failure(workdir, monkeypatch):
    stub_network_steps(monkeypatch)
    seen = []
    monkeypatch.setattr(wanted, "run", lambda conn, env: seen.append(True) or (_ for _ in ()).throw(RuntimeError("x")))
    assert build.main([]) == 0
    assert seen == [True]
