"""How a fund's name reads: the filed name cleaned up, never invented.

Pure functions, no network. `publish(filed, ...)` takes the name as the SEC filing gives it, `"{series} — {class}"` for a share
class or just the series name, and returns `(n, nf)`: the name to show and the filed name (`nf` is None when the two are the same).

Rules, in order (the README lists them too):

1. A hand-picked "street" name from data/names.json (by ticker or class id) wins over every rule below.
2. `(R)`, `(TM)`, `®` and `™` come out, and so do a trailing `, Inc.` / `Inc` and a trailing `, Series 1`.
3. A part with no lowercase letters becomes title case (small words lower, acronyms kept, see KEEP). A part that already
   has lowercase letters is never touched.
4. A Vanguard fund whose class is `ETF Shares` reads `Vanguard X ETF`.
5. A registrant on the American Funds list in data/names.json (matched by its CIK) gets `American Funds ` in front of the
   filed series name (never doubled). The stored name is used only when the filed name is a short form of it.
6. A class that repeats the series name, or adds nothing, is dropped; a class that starts with the series name keeps
   only what follows (`Class A`).
"""
from __future__ import annotations

import functools
import json
import re
from pathlib import Path

SEP = " — "
DATA = Path(__file__).resolve().parent.parent / "data" / "names.json"

SMALL = {"OF", "AND", "THE", "FOR", "IN", "ON", "AT", "TO", "A", "AN", "&"}
# Tokens written as given (no lowercase letters here, so they stay as they are in an all-caps name). A word of two to four
# letters with no vowel is also kept (RBC, TCW, BNY, NY) unless it is in ABBREV.
KEEP = {
    "ETF", "ETFS", "ETN", "ETP", "S&P", "U.S.", "US", "USA", "UK", "EU", "MSCI", "FTSE", "CRSP", "ESG", "REIT", "REITS", "AI",
    "TIPS", "PIMCO", "SPDR", "ACWI", "EAFE", "EM", "IG", "HY", "IPO", "SMA", "MLP", "BDC", "NYSE", "OTC", "LLC", "LP", "AB",
    "AIG", "AXA", "BMO", "UBS", "ING", "GMO", "SEI", "MFS", "AQR", "DWS", "TCW", "RBC", "BNY", "HSBC", "DFA", "PGIM", "TIAA",
    "CREF", "CIBC", "SAAT", "SIIT", "SIMT", "SEI", "AIM", "ALPS", "AMG", "ARK", "IQ", "EUPAC", "AMCAP", "GAMCO", "SMID", "ICE", "BBB", "CLO", "MBS", "ABS", "USD",
    "GNMA", "TSLA", "PANW", "SHOP", "SAI", "KAR", "FPA", "RAE", "EQ", "REX", "SDIT", "AAM", "NAA", "ARGA", "MA", "IA", "IB", "AAA",
    "EUR", "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII", "XIII", "XIV", "XV", "NAV", "AMT", "TR", "FX",
}
# Brands and compounds with their own capitals.
MIXED = {
    "JPMORGAN": "JPMorgan", "BLACKROCK": "BlackRock", "ISHARES": "iShares", "WISDOMTREE": "WisdomTree", "PROSHARES": "ProShares",
    "VANECK": "VanEck", "MAINSTAY": "MainStay", "NASDAQ": "Nasdaq", "SMALLCAP": "SmallCap", "MIDCAP": "MidCap",
    "LARGECAP": "LargeCap", "ETFMG": "ETFMG", "ALLIANCEBERNSTEIN": "AllianceBernstein",
    "PROFUND": "ProFund", "PROFUNDS": "ProFunds", "DOUBLELINE": "DoubleLine", "CLEARBRIDGE": "ClearBridge", "LIBERTYQ": "LibertyQ",
    "ALPHASIMPLEX": "AlphaSimplex", "MUNIYIELD": "MuniYield", "MUNIHOLDINGS": "MuniHoldings", "MUNICASH": "MuniCash",
    "FEDFUND": "FedFund", "METWEST": "MetWest", "TEMPCASH": "TempCash",
    "ULTRASECTOR": "UltraSector", "ULTRASHORT": "UltraShort", "ULTRABULL": "UltraBull", "ULTRABEAR": "UltraBear",
    "ULTRASMALL": "UltraSmall", "ULTRAMID": "UltraMid", "ULTRANASDAQ": "UltraNasdaq", "ULTRADOW": "UltraDow",
}
# Short words with no vowel that are abbreviations of a word, not acronyms.
ABBREV = {"LTD", "FD", "GRP", "TRST", "STK", "BD", "MGMT", "INTL", "MKT", "MKTS", "CPTL", "PRTF", "SHS", "FDS", "GRTH", "BLDG", "CMN", "SM", "CL", "CLS", "CTR"}
# Pairs an all-caps filing writes with a space where the name takes a hyphen.
HYPHENS = (("Tax Exempt", "Tax-Exempt"), ("Tax Free", "Tax-Free"), ("Tax Managed", "Tax-Managed"), ("Tax Aware", "Tax-Aware"),
           ("Short Term", "Short-Term"), ("Intermediate Term", "Intermediate-Term"), ("Limited Term", "Limited-Term"),
           ("Long Term", "Long-Term"))
NOTHING = {"shares", "class shares", "common shares", "fund shares", "common stock"}
MARKS = re.compile(r"\((?:R|TM|SM)\)|[®™℠]", re.I)
TRAIL_INC = re.compile(r"(?:\s*,\s*|\s+)Inc\.?$", re.I)
TRAIL_SERIES = re.compile(r"\s*,\s*Series\s+\d+$", re.I)
VANGUARD = re.compile(r"^Vanguard\s+(.+?)(?:\s+Index)?\s+Fund$", re.I)
INITIALS = re.compile(r"^(?:[A-Z]\.)+[A-Z]?\.?$")
ORDINAL = re.compile(r"^(\d+)(ST|ND|RD|TH)$")
APOS = re.compile(r"^([DOL])'(\w)", re.I)
WORD = re.compile(r"[A-Za-z0-9]+")


def _has_lower(text: str) -> bool:
    return any(c.islower() for c in text)


def _has_letter(text: str) -> bool:
    return any(c.isalpha() for c in text)


def _piece(p: str, first: bool, last: bool, prev: str) -> str:
    """One hyphen- or slash-free piece of an all-caps name."""
    if not p:
        return p
    base = p.rstrip(".").upper()
    dots = p[len(p.rstrip(".")):]
    up = p.upper()
    if INITIALS.match(up):
        return up
    if base in MIXED:
        return MIXED[base] + dots
    if base in KEEP:
        return base + dots
    if prev.upper() in ("CLASS", "SERIES") and base.isalpha() and len(base) <= 3:
        return base + dots                           # Class AAA, Series B
    if base == "A":    # an article is small; the letter in "Class A" or at the end of a name is a letter
        return "a" if not first and not last and prev.upper() not in ("CLASS", "SERIES", "PORTFOLIO", "PLAN", "FUND") else "A"
    if base in SMALL and not first:
        return base.lower() + dots
    if len(base) == 1 and base.isalpha():
        return base + dots
    if base in ABBREV:
        return base.capitalize() + dots
    m = ORDINAL.match(base)
    if m:
        return m.group(1) + m.group(2).lower() + dots
    if any(c.isdigit() for c in base):
        return up                                    # 2030, R6, 529, 037833100: digits keep their letters upper
    if "&" in base and all(len(part) <= 3 for part in base.split("&")):
        return up                                    # S&P, AT&T, P&G
    if 2 <= len(base) <= 4 and base.isalpha() and not set(base) & set("AEIOU"):
        return up                                    # RBC, TCW, NY
    m = APOS.match(base)
    if m:                                            # O'NEIL -> O'Neil, D'ARCY -> D'Arcy
        return base[:3].upper() + base[3:].lower() + dots
    return base[:1].upper() + base[1:].lower() + dots


def title_case(text: str) -> str:
    """Title case for a name with no lowercase letters. Small words lower except the first; acronyms in KEEP stay upper."""
    words = text.split()
    out, prev = [], ""
    for i, w in enumerate(words):
        lead = re.match(r"^[\(\[\"']*", w).group(0)
        rest = w[len(lead):]
        trail = re.search(r"[\)\]\",;:]*$", rest).group(0)
        core = rest[:len(rest) - len(trail)]
        parts = re.split(r"([-/])", core)
        first_word, last_word = i == 0, i == len(words) - 1
        done = []
        for j, part in enumerate(parts):
            if part in ("-", "/"):
                done.append(part)
            else:
                done.append(_piece(part, first_word and j == 0, last_word and j == len(parts) - 1, prev))
        out.append(lead + "".join(done) + trail)
        prev = core
    result = " ".join(out)
    for a, b in HYPHENS:
        result = re.sub(rf"\b{a}\b", b, result)
    return result


def _marks(text: str) -> str:
    return re.sub(r"\s{2,}", " ", MARKS.sub("", text)).strip()


def _tidy(text: str) -> str:
    """Marks, a trailing Inc and a trailing Series 1 out; repeated until nothing more comes off."""
    prev = None
    text = _marks(text)
    while prev != text:
        prev = text
        text = TRAIL_SERIES.sub("", TRAIL_INC.sub("", text)).strip()
    return text


def _case(text: str) -> str:
    return title_case(text) if _has_letter(text) and not _has_lower(text) else text


def _tokens(text: str) -> list[str]:
    """Lower-case letters and digits of a name, as a list of words; marks and `, Inc.` ignored."""
    return [w.lower() for w in WORD.findall(TRAIL_INC.sub("", _marks(text)))]


def _strip_series(cls: str, series: str) -> str:
    """The class with a leading copy of the series name taken off ('' when nothing is left)."""
    s_tok = _tokens(series)
    if not s_tok:
        return cls
    seen, end = [], 0
    for m in WORD.finditer(cls):
        if len(seen) == len(s_tok):
            break
        seen.append(m.group(0).lower())
        end = m.end()
    if seen == s_tok:
        return re.sub(r"^[\s,;:.\-–—]+", "", cls[end:]).strip()
    return cls


def _short(text: str) -> list[str]:
    """Words of a name for comparing a filed name with a stored one: `Co` is `Company`, hyphens and case do not count."""
    return ["company" if w == "co" else w for w in _tokens(text)]


def _brand(series: str, prefix: str, stored: str) -> str:
    """The family prefix added to the filed series name (once). The stored name only stands in when the filed name is a
    short form of it (`Investment Co of America`); a registrant's other series keep their own filed name."""
    if re.match(rf"{re.escape(prefix)}(?:\s|$)", series, re.I):
        return series
    return f"{prefix} {stored if _short(series) == _short(stored) else series}"


def _cik(value) -> str | None:
    try:
        return str(int(str(value).strip()))
    except (TypeError, ValueError):
        return None


@functools.lru_cache(maxsize=1)
def default() -> dict:
    return load(DATA)


def load(path) -> dict:
    """data/names.json: `street` (ticker or class id -> {name, src}) and `brands` (family -> {prefix, registrants})."""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    brands = {}
    for fam in (cfg.get("brands") or {}).values():
        for cik, e in (fam.get("registrants") or {}).items():
            brands[_cik(cik)] = (fam["prefix"], e["name"])
    return {"street": {k.upper(): v["name"] for k, v in (cfg.get("street") or {}).items()}, "brands": brands}


def _street(cfg: dict, ticker, class_id) -> str | None:
    return cfg["street"].get((class_id or "").upper()) or cfg["street"].get((ticker or "").upper())


def series_street(rows, cfg: dict | None = None) -> str | None:
    """The street name for a whole series, from its `(ticker, class_id)` rows: only when every row has a street name and
    they are all the same (so a series with one ticker takes that ticker's name). Otherwise None, and the series keeps its
    own filed name."""
    cfg = cfg if cfg is not None else default()
    found = {_street(cfg, t, c) for t, c in rows}
    return found.pop() if len(found) == 1 and None not in found else None


def publish(filed: str | None, *, cik=None, ticker: str | None = None, class_id: str | None = None,
            street: str | None = None, cfg: dict | None = None) -> tuple[str | None, str | None]:
    """`(n, nf)` for a name as filed. `nf` is the filed name, or None when it is the same as `n`. `street` is a street name
    already settled by the caller (`series_street`); without it the ticker and class id are looked up."""
    if filed is None or not str(filed).strip():
        return None, None
    filed = str(filed)
    cfg = cfg if cfg is not None else default()
    street = street or _street(cfg, ticker, class_id)
    shown = street or _build(filed, _cik(cik), cfg)
    return shown, (None if filed == shown else filed)


def _build(filed: str, cik: str | None, cfg: dict) -> str:
    series, _, cls = filed.partition(SEP)
    series, cls = _tidy(series), _tidy(cls)
    series, cls = _case(series), _case(cls)
    if not series:
        return filed
    cls = _strip_series(cls, series) if cls else ""
    if cls.lower() in ("etf shares",):
        m = VANGUARD.match(series)
        if m:
            return f"Vanguard {m.group(1)} ETF"
        if "etf" in _tokens(series):
            cls = ""
    brand = cfg["brands"].get(cik) if cik else None
    if brand:
        series = _brand(series, *brand)
    if _tokens(cls) == [] or " ".join(_tokens(cls)) in NOTHING:
        cls = ""
    return f"{series}{SEP}{cls}" if cls else series
