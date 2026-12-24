"""Ordinary values for a field, going by its name.

Tests are read by people: a card number should look like one. And the same
number in every file means that records find each other from the start.
"""

from __future__ import annotations

import re

DATES = {10: b"%04d-%02d-%02d", 8: b"%04d%02d%02d"}
NUMBERS = {"NUM", "NO", "NBR", "NUMBER", "ID", "KEY", "ACCOUNT", "ACCT", "ACCNO", "CUSTNO", "REF"}
WORDS: tuple[tuple[str, bytes], ...] = (
    ("COUNTRY", b"USA"), ("STATE", b"NY"), ("CITY", b"ALBANY/DAYTON/TUCSON"), ("ZIP|POSTCODE|POSTAL", b"10001"), ("PHONE|TEL", b"(212)555-0147"),
    ("EMAIL|MAIL", b"marie@example.com/paul@example.com"), ("ADDR|ADDRESS|STREET|LINE", b"12 MAIN STREET"), ("PWD|PASSWORD|PASSWD", b"SECRET01/SECRET02/SECRET03"),
    ("FNAME|FIRST|FORENAME", b"MARIE/PAUL/ANNA/LOUIS/CLARA"), ("LNAME|LAST|SURNAME", b"MARTIN/KELLER/ROSSI/DUBOIS/BAKER"), ("MERCHANT|COMPANY|SHOP", b"CORNER BAKERY/CITY BOOKS/GREEN GARAGE"), ("NAME", b"MARIE MARTIN/PAUL KELLER/ANNA ROSSI"),
    ("DESC|DESCRIPTION|TEXT|COMMENT", b"PURCHASE/REFUND/RENEWAL"), ("GROUP", b"STANDARD"), ("CURRENCY|CURR", b"USD"),
)


def sample(name: str, size: int, n: int) -> bytes | None:
    """Text for a field of this name, the n-th of its kind."""
    parts = set(re.split(r"[-_]", name.upper()))
    if any(p in ("TS", "TIMESTAMP") for p in parts) and size >= 19:
        return b"2026-12-24 10:30:15.000000"[:size].ljust(size)
    if any(p in ("DATE", "DT", "DOB", "BIRTH") or p.endswith("DATE") for p in parts) and size in DATES:
        return DATES[size] % _day(parts)
    if "TIME" in parts and size in (6, 8):
        return b"103015" if size == 6 else b"10:30:15"
    if "CARD" in parts and parts & NUMBERS and size == 16:
        return b"4%015d" % (n % 10**15)
    if parts & NUMBERS and size >= 4:
        return b"%0*d" % (size, n % 10 ** min(size, 18))
    for words, text in WORDS:
        if not parts.isdisjoint(words.split("|")):
            several = text.split(b"/")
            text = several[(n - 1) % len(several)]
            return text.ljust(size) if len(text) <= size else text.split()[0].ljust(size) if len(text.split()[0]) <= size else None
    if parts & {"CD", "CODE", "TYPE", "CAT"} and 1 < size <= 6:
        return b"%0*d" % (size, n % 10**size)
    if parts & {"STATUS", "FLAG", "IND", "ACTIVE"} and size == 1:
        return b"Y"
    return None


def day(name: str, digits: int) -> int | None:
    """The same for a date kept as a number."""
    parts = set(re.split(r"[-_]", name.upper()))
    if digits not in (6, 8) or not any(p in ("DATE", "DT", "DOB") or p.endswith("DATE") for p in parts):
        return None
    y, m, d = _day(parts)
    return (y if digits == 8 else y % 100) * 10000 + m * 100 + d


def _day(parts: set[str]) -> tuple[int, int, int]:
    if any(p.startswith("EXPIR") for p in parts):
        return 2028, 3, 31
    if parts & {"DOB", "BIRTH"}:
        return 1984, 5, 17
    if parts & {"OPEN", "OPENED", "START", "ISSUE", "REISSUE"}:
        return 2024, 1, 15
    return 2026, 12, 24
