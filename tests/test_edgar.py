from datetime import date

from pipeline import edgar, net
from pipeline.edgar import parse_form_idx
from tests.helpers import ROOT

FIX = ROOT / "tests" / "fixtures"


def read_text(p):
    return p.read_text(encoding="utf-8")


def test_parse_form_idx():
    rows = parse_form_idx(read_text(FIX / "daily_form_idx.txt"))
    assert any(r["form"] == "NPORT-P/A" for r in rows) and all(r["path"].startswith("edgar/data/") for r in rows)


def test_parse_form_idx_fields_and_spaces_in_form():
    rows = parse_form_idx(read_text(FIX / "daily_form_idx.txt"))
    first = rows[0]
    assert first == {"form": "NPORT-P", "company": "ADVISORS SERIES TRUST", "cik": "1027596", "date": "20261218",
                     "path": "edgar/data/1027596/0001193125-26-502631.txt"}
    assert any(r["form"] == "1-A POS" and r["company"] == "Olympic Group Inc" for r in rows)
    assert len(rows) == 19  # the 11-line header block is skipped


def test_form_idx_url_and_404(monkeypatch):
    seen = []

    def fake_get(url, **kw):
        seen.append(url)
        raise net.FetchError(404, url)

    monkeypatch.setattr(net, "get", fake_get)
    assert edgar.form_idx(date(2026, 12, 19)) == []
    assert seen == ["https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/form.20261219.idx"]


def test_form_idx_parses(monkeypatch):
    body = (FIX / "daily_form_idx.txt").read_bytes()
    monkeypatch.setattr(net, "get", lambda url, **kw: body)
    assert len(edgar.form_idx(date(2026, 12, 18))) == 19


def test_form_idx_403_is_no_index_that_day(monkeypatch):
    # SEC Archives answer 403 with a short error page, not 404, for an index file that does not exist
    monkeypatch.setattr(net, "get", lambda url, **kw: (_ for _ in ()).throw(net.FetchError(403, url)))
    got = edgar.form_idx(date(2026, 10, 12))
    assert got == [] and isinstance(got, edgar.NoIndex)


def test_form_idx_other_status_still_raises(monkeypatch):
    monkeypatch.setattr(net, "get", lambda url, **kw: (_ for _ in ()).throw(net.FetchError(500, url)))
    try:
        edgar.form_idx(date(2026, 10, 12))
    except net.FetchError as e:
        assert e.status == 500
    else:
        raise AssertionError("expected FetchError")


def test_form_idx_found_is_a_plain_list(monkeypatch):
    body = (FIX / "daily_form_idx.txt").read_bytes()
    monkeypatch.setattr(net, "get", lambda url, **kw: body)
    assert not isinstance(edgar.form_idx(date(2026, 12, 18)), edgar.NoIndex)
