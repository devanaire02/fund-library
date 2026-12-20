"""Shared fixtures. `built_db` runs the loaders on the captured fixtures with every network call stubbed."""
import io
import shutil
import zipfile
from datetime import date

import pytest

from pipeline import classify, fees, holdings, net, store, tickers
from tests.helpers import ROOT, load

FIX = ROOT / "tests" / "fixtures"
RR_BASE = fees.RR_BASE
CLASS_WITHOUT_FEES = "C000094038"      # VXUS: in the ticker files, but no fee row in the captured prospectus data


def _zip_folder(folder, zip_path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.iterdir()):
            z.write(p, p.name)
    return zip_path


def _rr_zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted((FIX / "rr").iterdir()):
            z.write(p, p.name)
    return buf.getvalue()


@pytest.fixture(scope="session")
def built_db_path(tmp_path_factory):
    """A state database built once from the fixtures: tickers, one bulk quarter, fees, securities."""
    root = tmp_path_factory.mktemp("built")
    mp = pytest.MonkeyPatch()
    rr = _rr_zip_bytes()

    def fake_json(url, **kw):
        if url.endswith("company_tickers_mf.json"):
            return load("company_tickers_mf.json")
        if url.endswith("company_tickers_exchange.json"):
            return load("company_tickers_exchange.json")
        if url.endswith("company_tickers.json"):
            return load("company_tickers.json")
        raise net.FetchError(404, url)

    def fake_get(url, **kw):
        if url == RR_BASE + "2026-10_rr1.zip":
            return rr
        raise net.FetchError(404, url)

    mp.setattr(net, "get_json", fake_json)
    mp.setattr(net, "get", fake_get)
    mp.setattr(fees, "_today", lambda: date(2026, 10, 15))
    try:
        bulk = root / "bulk"
        shutil.copytree(FIX / "bulk", bulk)
        zpath = _zip_folder(bulk, root / "2026q3_nport.zip")
        conn = store.connect(str(root / "state" / "library.db"))
        tickers.refresh(conn)
        holdings.load_bulk(conn, zpath)
        store.set_meta(conn, "daily_through", "2026-10-01")
        store.set_meta(conn, "rr_loader", fees.RR_LOADER)
        store.set_meta(conn, "rr_loaded", "2026-09")
        fees.refresh_monthly(conn)
        classify.build_securities(conn)
        classify.assign(conn)
        conn.close()
    finally:
        mp.undo()
    return root / "state" / "library.db"


@pytest.fixture
def built_db(built_db_path, tmp_path):
    """A private copy of the built database, open."""
    dest = tmp_path / "copy" / "library.db"
    dest.parent.mkdir()
    shutil.copy(built_db_path, dest)
    conn = store.connect(str(dest))
    yield conn
    conn.close()
