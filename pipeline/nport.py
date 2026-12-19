"""Parse one SEC N-PORT filing (a fund's full holdings list) into a fund row and position rows.

Pure parsing: no network. The output dicts use the `funds` and `positions` column names from
pipeline/store.py (positions without `series_key`; `n` is the 1-based order in the filing).

Rules:
- Unknown is never zero. A missing number or identifier is None. "N/A" and all-zero identifiers
  (CUSIP, LEI) are None.
- report_date is genInfo/repPdDate (the as-of date), never repPdEnd (the fiscal-year end).
- pct is pctVal / 100. Negative weights and values are kept.
"""
import re
import xml.etree.ElementTree as ET

_NA = {"", "N/A", "NA", "NONE"}


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else tag


def _child(el, name):
    if el is None:
        return None
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el, name):
    return [] if el is None else [c for c in el if _local(c.tag) == name]


def _text(el):
    if el is None or el.text is None:
        return None
    t = el.text.strip()
    return None if t.upper() in _NA else t


def _ident(el):
    """Identifier text: None for missing, N/A or all-zero values."""
    t = _text(el)
    if t is None or not t.strip("0"):
        return None
    return t


def _ident_attr(el, name):
    """An identifier held in an attribute: None for missing, N/A or all-zero values (as `_ident` does for text)."""
    v = _attr(el, name)
    return None if v is None or not v.strip("0") else v


def _num(el):
    t = _text(el)
    if t is None:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _attr(el, name):
    if el is None:
        return None
    v = el.get(name)
    if v is None:
        return None
    v = v.strip()
    return None if v.upper() in _NA else v


def series_key(series_id, cik):
    """The series id, or C:{cik} for trust filers (SPY and the like) that file "N/A"."""
    if series_id is None or series_id.strip().upper() in _NA:
        return f"C:{int(cik)}"
    return series_id.strip()


def bond_metrics(net_assets, dv01_total, cs01_ig, cs01_hy):
    """(duration in years, investment-grade share), None where an input is missing.

    Duration = dv01_total / net_assets * 10000. IG share = cs01_ig / (cs01_ig + cs01_hy).
    A zero net_assets or dv01_total gives no duration; a zero IG+HY total gives no share.
    """
    dur = None
    if net_assets and dv01_total:
        dur = dv01_total / net_assets * 10000
    ig = None
    if cs01_ig is not None and cs01_hy is not None and (cs01_ig + cs01_hy):
        ig = cs01_ig / (cs01_ig + cs01_hy)
    return dur, ig


def _sum_periods(els):
    """Absolute value of the sum of every @period* attribute across the elements; None if none.

    Filers report these sensitivities with either sign, so the magnitude is what is kept.
    """
    vals = []
    for el in els:
        for k, v in el.attrib.items():
            if k.startswith("period"):
                try:
                    vals.append(float(v))
                except ValueError:
                    pass
    return abs(sum(vals)) if vals else None


def _deriv_cat(sec):
    d = _child(sec, "derivativeInfo")
    if d is None:
        return None
    for c in d:
        return _attr(c, "derivCat") or _local(c.tag)
    return None


def _position(n, sec):
    ac = _child(sec, "assetConditional")
    ic = _child(sec, "issuerConditional")
    ids = _child(sec, "identifiers")
    pct = _num(_child(sec, "pctVal"))
    return {
        "n": n,
        "name": _text(_child(sec, "name")),
        "title": _text(_child(sec, "title")),
        "lei": _ident(_child(sec, "lei")),
        "cusip": _ident(_child(sec, "cusip")),
        "isin": _ident_attr(_child(ids, "isin"), "value"),
        "ticker": _attr(_child(ids, "ticker"), "value"),
        "pct": None if pct is None else pct / 100,
        "value_usd": _num(_child(sec, "valUSD")),
        "balance": _num(_child(sec, "balance")),
        "unit": _text(_child(sec, "units")),
        "asset_cat": _attr(ac, "desc") or _text(_child(sec, "assetCat")),
        "issuer_cat": _attr(ic, "desc") or _text(_child(sec, "issuerCat")),
        "country": _text(_child(sec, "invCountry")),
        "deriv_cat": _deriv_cat(sec),
    }


def parse_filing(xml, accession, cik, filed, form="NPORT-P"):
    """Parse one N-PORT filing into (fund dict, [position dicts])."""
    root = ET.fromstring(xml)
    form_data = _child(root, "formData")
    gen = _child(form_data, "genInfo")
    info = _child(form_data, "fundInfo")

    key = series_key(_text(_child(gen, "seriesId")), cik)
    net_assets = _num(_child(info, "netAssets"))

    dv01_els = [d for cm in _children(_child(info, "curMetrics"), "curMetric")
                for d in _children(cm, "intrstRtRiskdv01")]
    dur, ig = bond_metrics(
        net_assets,
        _sum_periods(dv01_els),
        _sum_periods(_children(info, "creditSprdRiskInvstGrade")),
        _sum_periods(_children(info, "creditSprdRiskNonInvstGrade")),
    )

    # Trust filers file seriesName "N/A"; their own name is the registrant's (regName).
    name = _text(_child(gen, "seriesName")) or _text(_child(gen, "regName"))

    fund = {
        "series_key": key,
        "name": name,
        "lei": _ident(_child(gen, "seriesLei")),
        "net_assets": net_assets,
        "report_date": _text(_child(gen, "repPdDate")),
        "filed": filed,
        "form": form,
        "accession": accession,
        "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{re.sub(r'[^0-9A-Za-z]', '', accession)}/",
        "dur": dur,
        "ig": ig,
    }
    secs = _children(_child(form_data, "invstOrSecs"), "invstOrSec")
    return fund, [_position(i, s) for i, s in enumerate(secs, 1)]
