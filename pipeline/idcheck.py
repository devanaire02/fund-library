"""What a CUSIP or ISIN looks like, and how to find one inside text and take it out.

Shared by the rollup, which scrubs identifiers out of what it builds, and publish, whose guard drops any document that
still carries one. Both use the same `Banned` scan, so whatever the guard would catch the rollup has already removed.
"""
from __future__ import annotations

import functools
import re

# our own id shapes: series, class, X:/U:/C: keys, FIGI, LEI. A window of one of these can equal a CUSIP by chance,
# so they are compared whole instead of scanned. Each shape is too short or too fixed to hold a CUSIP as free text.
_X = r"X:[A-Z][A-Z0-9.\-]{0,7}"
OWN = re.compile(rf"(?:[SC]\d{{9}}|C:\d{{1,8}}|{_X}|U:(?:S\d{{9}}|C:\d{{1,8}}|{_X}):\d{{1,6}}|BBG[A-Z0-9]{{9}})")
_LEI = re.compile(r"[A-Z0-9]{18}\d{2}")


@functools.lru_cache(maxsize=1 << 18)      # the same issuer LEIs come up in fund after fund
def lei_ok(v: str) -> bool:
    """ISO 17442: letters become 10..35 and the whole number mod 97 is 1."""
    return bool(_LEI.fullmatch(v)) and int("".join(str(int(c, 36)) for c in v)) % 97 == 1


_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
_CUSIP_VALUES = {**{str(d): d for d in range(10)}, **{chr(65 + i): 10 + i for i in range(26)}, "*": 36, "@": 37, "#": 38}


def cusip_ok(v: str) -> bool:
    """A real CUSIP: nine characters whose last digit is the modulus-10 "double-add-double" check of the first eight."""
    if len(v) != 9 or not v[8].isdigit() or any(c not in _CUSIP_VALUES for c in v[:8]):
        return False
    total = 0
    for i, c in enumerate(v[:8]):
        n = _CUSIP_VALUES[c] * (2 if i % 2 else 1)
        total += n // 10 + n % 10
    return (10 - total % 10) % 10 == int(v[8])


def isin_ok(v: str) -> bool:
    """A real ISIN: two letters, nine letters or digits and a digit, passing the Luhn check once letters become 10..35."""
    if not _ISIN.fullmatch(v):
        return False
    digits = "".join(str(int(c, 36)) for c in v)
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (2 if i % 2 else 1)
        total += n // 10 + n % 10
    return total % 10 == 0


RUN = re.compile(r"\S{9,}")      # only a stretch of 9+ characters can hold a CUSIP, so most names skip the window scan
_TOKEN = re.compile(r"[A-Z0-9*@#]+")


def _shaped_token(tok: str) -> bool:
    """A whole token that is a CUSIP or an ISIN by its check digit. A FIGI (BBG + nine) can pass the ISIN check by
    chance, so it is never taken for one."""
    if len(tok) == 9:
        return cusip_ok(tok)
    return len(tok) == 12 and not tok.startswith("BBG") and isin_ok(tok)


def _upper(text: str) -> str:
    """text.upper() with one character per character, so positions line up with `text`. A character whose upper case
    is longer (or not ASCII) cannot be part of an identifier and becomes a space."""
    up = text.upper()
    if len(up) == len(text) and up.isascii():
        return up
    return "".join(u if len(u := ch.upper()) == 1 and u.isascii() else " " for ch in text)


def has_shaped(text: str | None) -> bool:
    """Whether any token in the text (a run of letters, digits and * @ #) is itself a CUSIP or an ISIN."""
    if not text or not RUN.search(text):
        return False
    return any(_shaped_token(m.group()) for m in _TOKEN.finditer(_upper(text)))


class Banned:
    """Every CUSIP and ISIN in `positions` (and the CUSIP inside a US/CA ISIN), looked up by 9- and 12-character window."""

    def __init__(self, conn=None, nine=(), twelve=()):
        self.nine: set[str] = set(nine)
        self.twelve: set[str] = set(twelve)
        if conn is None:
            return
        for cusip, isin in conn.execute("SELECT DISTINCT cusip, isin FROM positions WHERE cusip IS NOT NULL OR isin IS NOT NULL"):
            # only a value that is a real identifier is banned: an ordinary nine- or twelve-letter word that landed in an
            # identifier column would otherwise drop every fund whose name contains it
            for v in (cusip, isin):
                v = (v or "").strip().upper()
                if cusip_ok(v):
                    self.nine.add(v)
                elif isin_ok(v):
                    self.twelve.add(v)
            isin = (isin or "").strip().upper()
            if isin_ok(isin) and isin[:2] in ("US", "CA"):
                self.nine.add(isin[2:11])

    def in_text(self, text: str) -> bool:
        if OWN.fullmatch(text) or lei_ok(text):
            return text.upper() in self.nine or text.upper() in self.twelve
        for run in RUN.findall(text.upper()):
            n = len(run)
            if self.nine and any(run[i:i + 9] in self.nine for i in range(n - 8)):
                return True
            if self.twelve and n >= 12 and any(run[i:i + 12] in self.twelve for i in range(n - 11)):
                return True
        return False

    def flags(self, text: str | None) -> bool:
        """Whether the text holds a banned identifier (as the publish guard finds them) or a token shaped like one."""
        if not text or (len(text) < 9 and text.isascii()):     # too short to hold either (upper case keeps the length)
            return False
        return self.in_text(text) or has_shaped(text)

    def scrub(self, text: str | None) -> str | None:
        """The text with every banned identifier window and every identifier-shaped token taken out.

        Text that holds neither comes back exactly as it was. Otherwise what is left has its spaces collapsed, and is
        None when nothing is left. Afterwards `flags` is false for the result: should anything still be found (it
        cannot, short of a bug), the whole text is dropped rather than published."""
        if not text or not self.flags(text):
            return text
        up = _upper(text)
        cut = bytearray(len(text))
        for m in RUN.finditer(up):
            s, run = m.start(), m.group()
            n = len(run)
            for size, ids in ((9, self.nine), (12, self.twelve)):
                if ids:
                    for i in range(n - size + 1):
                        if run[i:i + size] in ids:
                            cut[s + i:s + i + size] = b"\1" * size
        for m in _TOKEN.finditer(up):
            if _shaped_token(m.group()):
                cut[m.start():m.end()] = b"\1" * (m.end() - m.start())
        left = " ".join("".join(ch for ch, c in zip(text, cut) if not c).split()) or None
        return None if left is not None and self.flags(left) else left
