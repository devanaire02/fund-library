import json
import shutil

import pytest

from pipeline import build, classify, fees, fresh, holdings, identify, store, style, taxdata, tickers


def copy_db(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest)


def stub_network_steps(monkeypatch, calls=None):
    """Replace every step that would touch the network with a recorder."""
    calls = [] if calls is None else calls

    def rec(name, result=None):
        def f(*a, **k):
            calls.append(name)
            return result
        return f
    for mod, name, result in [(tickers, "refresh", 0), (holdings, "bulk_due", None), (holdings, "load_bulk", 0),
                              (holdings, "catch_up", 0), (fees, "refresh_monthly", {}), (fees, "refresh_daily", 0),
                              (identify, "run", {}), (classify, "build_securities", 0), (classify, "sic_refresh", 0),
                              (classify, "gleif_refresh", 0), (classify, "wikidata_refresh", 0), (classify, "assign", None),
                              (style, "refresh", {}), (fresh, "refresh", {}), (taxdata, "yields_refresh", 0)]:
        monkeypatch.setattr(mod, name, rec(f"{mod.__name__.split('.')[-1]}.{name}", result))
    return calls


@pytest.fixture
def workdir(tmp_path, monkeypatch, built_db_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TIINGO_API_KEY", raising=False)
    copy_db(built_db_path, tmp_path / "state/library.db")
    return tmp_path


def manifest(d):
    return json.loads((d / "site/manifest.json").read_text())


def test_failed_step_still_publishes(monkeypatch, workdir, capsys):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(identify, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert build.main([]) == 0
    m = manifest(workdir)
    assert m["sources"]["openfigi"]["ok"] is False and m["sources"]["sec_nport"]["ok"] is True
    assert "::warning::identify: boom" in capsys.readouterr().out


def test_failure_warning_is_printed(monkeypatch, workdir, capsys):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(fresh, "refresh", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert build.main([]) == 0
    assert "::warning::fresh: down" in capsys.readouterr().out
    assert manifest(workdir)["sources"]["tickerinside"]["ok"] is False


def test_each_failed_part_marks_its_own_source(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    boom = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    monkeypatch.setattr(classify, "gleif_refresh", boom)
    monkeypatch.setattr(classify, "sic_refresh", boom)
    monkeypatch.setattr(style, "refresh", boom)
    assert build.main([]) == 0
    s = manifest(workdir)["sources"]
    assert s["gleif"]["ok"] is False and s["wikidata"]["ok"] is True
    assert s["sec_nport"]["ok"] is False and s["sec_facts"]["ok"] is False


def test_runs_the_steps_in_order(monkeypatch, workdir):
    monkeypatch.setenv("TIINGO_API_KEY", "k")
    calls = stub_network_steps(monkeypatch)
    assert build.main([]) == 0
    assert calls == ["holdings.bulk_due", "holdings.catch_up", "tickers.refresh", "fees.refresh_monthly", "fees.refresh_daily",
                     "identify.run", "classify.build_securities", "classify.sic_refresh", "classify.gleif_refresh",
                     "classify.wikidata_refresh", "classify.assign", "style.refresh", "fresh.refresh", "taxdata.yields_refresh"]


def test_only_runs_one_step(monkeypatch, workdir):
    calls = stub_network_steps(monkeypatch)
    assert build.main(["--only", "fresh"]) == 0
    assert calls == ["fresh.refresh"]
    assert not (workdir / "site").exists() and not (workdir / "version.json").exists()


def test_only_publish_writes_the_site(monkeypatch, workdir):
    calls = stub_network_steps(monkeypatch)
    assert build.main(["--only", "publish"]) == 0
    assert calls == [] and (workdir / "site/manifest.json").exists()


def test_empty_db_exits_1_and_publishes_nothing(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    stub_network_steps(monkeypatch)
    assert build.main([]) == 1
    assert not (tmp_path / "site").exists() and not (tmp_path / "version.json").exists()


def test_publish_failure_exits_1(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(build.publish, "write_site", lambda *a, **k: (_ for _ in ()).throw(ValueError("leak")))
    assert build.main([]) == 1


def test_version_json(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    assert build.main([]) == 0
    v = json.loads((workdir / "version.json").read_text())
    m = manifest(workdir)
    assert set(v) == {"version", "built", "counts"} and v["version"] == m["version"] and v["counts"] == m["counts"]


def test_tiingo_skipped_without_a_key(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    assert build.main([]) == 0
    assert manifest(workdir)["sources"]["tiingo"] == {"ok": True, "skipped": "no key"}


def test_tiingo_runs_with_a_key(monkeypatch, workdir):
    seen = {}
    stub_network_steps(monkeypatch)
    monkeypatch.setenv("TIINGO_API_KEY", "k")
    monkeypatch.setattr(taxdata, "yields_refresh", lambda conn, key, max_requests=25, today=None: seen.update(key=key, n=max_requests))
    assert build.main([]) == 0
    assert seen == {"key": "k", "n": 25} and manifest(workdir)["sources"]["tiingo"] == {"ok": True}


def test_sources_carry_progress_from_meta(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    assert build.main([]) == 0
    s = manifest(workdir)["sources"]
    assert s["sec_nport"]["bulk"] == "2026q3" and s["sec_nport"]["through"] == "2026-10-01"
    assert s["sec_rr"]["through"] == "2026-10"
    assert isinstance(s["openfigi"]["backlog"], int)
    assert s["tickerinside"]["accepted"] == 0 and "attribution" in s["tickerinside"]


def test_bulk_downloads_loads_and_deletes_the_zip(monkeypatch, workdir):
    calls = stub_network_steps(monkeypatch)
    url = "https://www.sec.gov/files/dera/data/form-n-port-data-sets/2026q4_nport.zip"
    seen = {}
    monkeypatch.setattr(holdings, "bulk_due", lambda conn: url)

    def dl(u, dest, **k):
        seen["url"], seen["dest"] = u, dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"zip")
        return 3

    def load(conn, path):
        seen["existed"] = path.exists()
        raise RuntimeError("bad zip")
    monkeypatch.setattr(build.net, "download", dl)
    monkeypatch.setattr(holdings, "load_bulk", load)
    assert build.main(["--only", "bulk"]) == 0
    assert seen["url"] == url and seen["existed"] and seen["dest"].name == "2026q4_nport.zip"
    assert not seen["dest"].exists()                      # deleted even though the load failed


def test_cold_loads_the_latest_quarter_even_when_none_is_due(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    heads = []
    monkeypatch.setattr(holdings, "_today", lambda: __import__("datetime").date(2026, 12, 19))
    monkeypatch.setattr(build.net, "head", lambda u: heads.append(u) or {})
    got = []
    monkeypatch.setattr(build.net, "download", lambda u, d, **k: got.append(u) or d.parent.mkdir(parents=True, exist_ok=True) or d.write_bytes(b"z"))
    monkeypatch.setattr(holdings, "load_bulk", lambda conn, p: got.append(p.name) or 0)
    assert build.main(["--cold", "--only", "bulk"]) == 0
    assert got == ["https://www.sec.gov/files/dera/data/form-n-port-data-sets/2026q4_nport.zip", "2026q4_nport.zip"]


def test_a_failure_does_not_stick(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    real = identify.run
    monkeypatch.setattr(identify, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("503")))
    assert build.main([]) == 0
    assert manifest(workdir)["sources"]["openfigi"]["ok"] is False
    monkeypatch.setattr(identify, "run", real)
    stub_network_steps(monkeypatch)
    assert build.main([]) == 0
    assert all(s["ok"] for s in manifest(workdir)["sources"].values())


def test_only_run_keeps_the_other_sources_saved_state(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(identify, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert build.main([]) == 0
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(fresh, "refresh", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("y")))
    assert build.main(["--only", "fresh"]) == 0
    assert build.main(["--only", "publish"]) == 0
    s = manifest(workdir)["sources"]
    assert s["openfigi"]["ok"] is False and s["tickerinside"]["ok"] is False and s["gleif"]["ok"] is True
    stub_network_steps(monkeypatch)
    assert build.main(["--only", "fresh", "--only", "fresh"]) == 0     # a clean fresh run clears only its own source
    assert build.main(["--only", "publish"]) == 0
    s = manifest(workdir)["sources"]
    assert s["tickerinside"]["ok"] is True and s["openfigi"]["ok"] is False


def test_backlog_comes_from_the_identify_run(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(identify, "run", lambda *a, **k: {"mapped": 1, "remaining": 7})
    monkeypatch.setattr(identify, "pending", lambda *a, **k: (_ for _ in ()).throw(AssertionError("scanned")))
    assert build.main([]) == 0
    assert manifest(workdir)["sources"]["openfigi"]["backlog"] == 7


def test_dropped_documents_warn(monkeypatch, workdir, capsys):
    stub_network_steps(monkeypatch)
    real = build.publish.rollup.all_funds
    monkeypatch.setattr(build.publish.rollup, "all_funds",
                        lambda c, t=None, **kw: iter(list(real(c, t, **kw)) + [("S9", {"na": float("nan")})]))
    assert build.main([]) == 0
    assert "::warning::publish: dropped 1 fund documents" in capsys.readouterr().out


# ---- steps that catch their own errors still mark their source (final review) ----

def _sources_after(monkeypatch, workdir, mod, name, result):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(mod, name, lambda *a, **k: result)
    assert build.main([]) == 0
    return {k: v["ok"] for k, v in manifest(workdir)["sources"].items()}


@pytest.mark.parametrize("mod, name, result, bad", [
    (fees, "refresh_monthly", {"months": [], "error": "2026-11: fetch failed: status=503"}, "sec_rr"),
    (identify, "run", {"mapped": 0, "remaining": 5, "stopped": "OpenFIGI request failed (429)"}, "openfigi"),
    (classify, "gleif_refresh", classify.Progress(0, attempted=3, errors=3), "gleif"),
    (classify, "wikidata_refresh", classify.Progress(0, attempted=2, errors=2), "wikidata"),
    (classify, "sic_refresh", classify.Progress(0, attempted=4, errors=4), "sec_nport"),
    (style, "refresh", {"ok": False, "reason": "VTI or VXUS has no series"}, "sec_facts"),
    (fresh, "refresh", {"fetched": 10, "accepted": 0, "stopped": "rate limited (429)"}, "tickerinside"),
])
def test_a_step_that_reports_its_own_failure_marks_its_source(monkeypatch, workdir, capsys, mod, name, result, bad):
    ok = _sources_after(monkeypatch, workdir, mod, name, result)
    assert ok[bad] is False and [k for k, v in ok.items() if not v] == [bad]
    assert f"::warning::" in capsys.readouterr().out


@pytest.mark.parametrize("mod, name, result", [
    (fees, "refresh_monthly", {"months": ["2026-11"], "error": None}),
    (identify, "run", {"mapped": 3, "remaining": 0}),
    (classify, "gleif_refresh", classify.Progress(9, attempted=3, errors=1)),       # a few misses are not an outage
    (classify, "wikidata_refresh", classify.Progress(0, attempted=0, errors=0)),    # nothing to ask is not an outage
    (classify, "sic_refresh", classify.Progress(7, attempted=8, errors=1)),
    (style, "refresh", {"ok": True, "waiting": "OpenFIGI still has 3 identifiers to map"}),
])
def test_a_clean_or_waiting_step_leaves_its_source_ok(monkeypatch, workdir, mod, name, result):
    assert all(_sources_after(monkeypatch, workdir, mod, name, result).values())


def test_a_deferred_style_month_shows_in_the_manifest_and_clears(monkeypatch, workdir):
    stub_network_steps(monkeypatch)
    monkeypatch.setattr(style, "refresh", lambda *a, **k: {"ok": True, "waiting": "OpenFIGI still has 9 identifiers to map"})
    assert build.main([]) == 0
    src = manifest(workdir)["sources"]["sec_facts"]
    assert src["ok"] is True and src["waiting"] == "OpenFIGI still has 9 identifiers to map"
    monkeypatch.setattr(style, "refresh", lambda *a, **k: {"ok": True, "us_names": 3})
    assert build.main([]) == 0
    assert "waiting" not in manifest(workdir)["sources"]["sec_facts"]


def test_each_step_logs_how_long_it_took(monkeypatch, workdir, caplog):
    monkeypatch.setenv("TIINGO_API_KEY", "k")
    stub_network_steps(monkeypatch)
    with caplog.at_level("INFO"):
        assert build.main([]) == 0
    took = {r.getMessage().split()[1] for r in caplog.records if r.name == "pipeline.build" and " took " in r.getMessage()}
    assert took >= set(build.STEPS)


def test_publish_logs_funds_built_and_seconds(built_db, tmp_path, caplog):
    from pipeline import publish
    with caplog.at_level("INFO", logger="pipeline.publish"):
        m = publish.write_site(built_db, tmp_path, sources={})
    line = next(r.getMessage() for r in caplog.records if r.name == "pipeline.publish" and "funds built" in r.getMessage())
    assert str(m["counts"]["funds"]) in line and " s" in line


@pytest.mark.parametrize("argv,restart", [(["--only", "fees"], False), (["--only", "fees", "--cold"], True)])
def test_cold_restarts_the_fee_data_sets(monkeypatch, workdir, argv, restart):
    stub_network_steps(monkeypatch)
    seen = []
    monkeypatch.setattr(fees, "refresh_monthly", lambda conn, **kw: seen.append(kw) or {})
    assert build.main(argv) == 0
    assert seen == [{"restart": restart}]


def test_the_build_prints_the_large_and_mid_names_left_without_a_style(monkeypatch, workdir, capsys):
    monkeypatch.setattr(style, "refresh", lambda *a, **k: {"ok": True, "unstyled": [["XOM", "2115436", 5, 1], [None, None, 0, 0]]})
    build.main(["--only", "style"])
    assert "style: unstyled (ticker CIK value/growth factors): XOM 2115436 5/1, ? ? 0/0" in capsys.readouterr().out.splitlines()
    monkeypatch.setattr(style, "refresh", lambda *a, **k: {"ok": True, "unstyled": []})
    build.main(["--only", "style"])
    assert "unstyled" not in capsys.readouterr().out
