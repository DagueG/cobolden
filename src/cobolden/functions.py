"""Intrinsic functions."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Context, Decimal
from typing import Any

from . import values as V
from .ast import Func, Num, Ref, Str
from .layout import NUM, TEXT, Type
from .machine import Field, NotModelled, temp

CTX = Context(prec=50)


def integer_type(size: int = 8) -> Type:
    return Type(NUM, "COMP-5", digits=18, signed=True, truncate=False)


def call(m: Any, f: Func) -> Any:
    handler = TABLE.get(f.name)
    if handler is None:
        raise NotModelled(f"FUNCTION {f.name}")
    args = expand(m, f.args)
    result = handler(m, args)
    if isinstance(result, bytes):
        result = temp(result)
    if m.symbolic is not None:
        result = m.symbolic.function(f.name, args, result)
        if isinstance(result, Field) and args and isinstance(args[0], Field):
            inner = args[0].label or (args[0].item.label() if args[0].item else "")
            result.label = f"{f.name}({inner})" if inner else ""
    if f.refmod is not None:
        return m._refmod(result, f.refmod)
    return result


def expand(m: Any, args: tuple[Any, ...]) -> list[Any]:
    """Arguments, with ``TABLE (ALL)`` turned into its elements."""
    out: list[Any] = []
    for e in args:
        if isinstance(e, Ref) and "ALL" in e.subs:
            item = e.item or m.resolve(e)
            rows: list[tuple[Any, ...]] = [()]
            for sub, dim in zip(e.subs, item.dims):
                if sub == "ALL":
                    count = dim.maximum if dim.depending is None else m.integer(dim.depending)
                    choices: list[Any] = [Num(Decimal(k), 4, 0, str(k)) for k in range(1, count + 1)]
                else:
                    choices = [sub]
                rows = [(*row, c) for row in rows for c in choices]
            out += [m.field(Ref(e.name, e.quals, row, e.refmod, e.line, e.file, item)) for row in rows]
        else:
            out.append(m.value(e))
    return out


def dec(m: Any, v: Any) -> Decimal:
    return V.to_decimal(m.number(v))


def approx(x: float | Decimal) -> V.Number:
    if isinstance(x, float):
        x = Decimal(repr(x))
    return V.from_decimal(x)


def real(function: Callable[..., float]) -> Callable[[Any, list[Any]], V.Number]:
    def run(m: Any, args: list[Any]) -> V.Number:
        try:
            return approx(function(*(float(dec(m, a)) for a in args)))
        except (ValueError, OverflowError):
            return 0, 0

    return run


def numbers(m: Any, args: list[Any]) -> list[V.Number]:
    return [m.number(a) for a in args]


def total(items: list[V.Number]) -> V.Number:
    out: V.Number = (0, 0)
    for x in items:
        out = V.add(out, x)
    return out


def pick(best: int) -> Callable[[Any, list[Any]], Any]:
    def run(m: Any, args: list[Any]) -> Any:
        chosen = args[0]
        for a in args[1:]:
            if m.compare(a, chosen) * best > 0:
                chosen = a
        return m.number(chosen) if m.is_numeric(chosen) else m.text(chosen)

    return run


def ordinal(best: int) -> Callable[[Any, list[Any]], V.Number]:
    def run(m: Any, args: list[Any]) -> V.Number:
        k = 0
        for i in range(1, len(args)):
            if m.compare(args[i], args[k]) * best > 0:
                k = i
        return k + 1, 0

    return run


def f_integer(m: Any, args: list[Any]) -> V.Number:
    v, s = m.number(args[0])
    return (v // V.pow10(s) if s > 0 else v * V.pow10(-s)), 0


def f_integer_part(m: Any, args: list[Any]) -> V.Number:
    return V.rescale(m.number(args[0]), 0), 0


def f_mod(m: Any, args: list[Any]) -> V.Number:
    a, b = (V.rescale(m.number(x), 0) for x in args)
    if b == 0:
        raise V.DivideByZero
    return a - b * (a // b), 0


def f_rem(m: Any, args: list[Any]) -> V.Number:
    a, b = numbers(m, args)
    if b[0] == 0:
        raise V.DivideByZero
    q = V.rescale(V.div(a, b), 0), 0
    return V.sub(a, V.mul(b, q))


def f_mean(m: Any, args: list[Any]) -> V.Number:
    return V.div(total(numbers(m, args)), (len(args), 0))


def f_median(m: Any, args: list[Any]) -> V.Number:
    items = sorted(V.to_decimal(x) for x in numbers(m, args))
    n = len(items)
    if n % 2:
        return V.from_decimal(items[n // 2])
    return V.div(V.add(V.from_decimal(items[n // 2 - 1]), V.from_decimal(items[n // 2])), (2, 0))


def f_midrange(m: Any, args: list[Any]) -> V.Number:
    items = [V.to_decimal(x) for x in numbers(m, args)]
    return V.div(V.add(V.from_decimal(min(items)), V.from_decimal(max(items))), (2, 0))


def f_range(m: Any, args: list[Any]) -> V.Number:
    items = [V.to_decimal(x) for x in numbers(m, args)]
    return V.sub(V.from_decimal(max(items)), V.from_decimal(min(items)))


def variance(m: Any, args: list[Any]) -> Decimal:
    items = [V.to_decimal(x) for x in numbers(m, args)]
    mean = CTX.divide(sum(items, Decimal(0)), Decimal(len(items)))
    return CTX.divide(sum((CTX.multiply(x - mean, x - mean) for x in items), Decimal(0)), Decimal(len(items)))


def f_present_value(m: Any, args: list[Any]) -> V.Number:
    rate = Decimal(1) + dec(m, args[0])
    out = Decimal(0)
    for k, a in enumerate(args[1:], 1):
        out += CTX.divide(dec(m, a), CTX.power(rate, k))
    return approx(CTX.plus(out))


def f_annuity(m: Any, args: list[Any]) -> V.Number:
    rate, periods = dec(m, args[0]), dec(m, args[1])
    if rate == 0:
        return approx(CTX.divide(Decimal(1), periods))
    return approx(CTX.divide(rate, Decimal(1) - CTX.power(Decimal(1) + rate, -periods)))


def f_factorial(m: Any, args: list[Any]) -> V.Number:
    return math.factorial(max(0, m.integer(args[0]))), 0


def f_sqrt(m: Any, args: list[Any]) -> V.Number:
    x = dec(m, args[0])
    return approx(CTX.sqrt(x)) if x >= 0 else (0, 0)


NUMBER_TEXT = r"\s*[+-]?\s*(\d+(\.\d*)?|\.\d+)\s*|\s*(\d+(\.\d*)?|\.\d+)\s*(\+|-|CR|DB)?\s*"
BASE = date(1600, 12, 31)


def f_date_of_integer(m: Any, args: list[Any]) -> V.Number:
    d = BASE + timedelta(m.integer(args[0]))
    return d.year * 10000 + d.month * 100 + d.day, 0


def f_day_of_integer(m: Any, args: list[Any]) -> V.Number:
    d = BASE + timedelta(m.integer(args[0]))
    return d.year * 1000 + d.timetuple().tm_yday, 0


def f_integer_of_date(m: Any, args: list[Any]) -> V.Number:
    n = m.integer(args[0])
    try:
        return (date(n // 10000, n // 100 % 100, n % 100) - BASE).days, 0
    except ValueError:
        return 0, 0


def f_integer_of_day(m: Any, args: list[Any]) -> V.Number:
    n = m.integer(args[0])
    try:
        return (date(n // 1000, 1, 1) - BASE).days + n % 1000 - 1, 0
    except ValueError:
        return 0, 0


def is_number(raw: bytes) -> bool:
    return re.fullmatch(NUMBER_TEXT, raw.decode("latin-1"), re.IGNORECASE) is not None and not raw.strip().startswith(b"\0")


def f_numval(m: Any, args: list[Any]) -> V.Number:
    raw = m.text(args[0])
    if not is_number(raw.replace(b".", b"").replace(b",", b".") if m.inst.program.decimal_comma else raw):
        return 0, 0
    return f_numval_c(m, args)


def f_numval_c(m: Any, args: list[Any]) -> V.Number:
    text = m.text(args[0]).decode("latin-1").upper()
    negative = "-" in text or "CR" in text or "DB" in text
    comma = m.inst.program.decimal_comma
    if comma:
        text = text.replace(".", "").replace(",", ".")
    value = scale = 0
    seen = False
    if sum("0" <= c <= "9" for c in text) > 38:
        return 0, 0  # as GnuCOBOL does
    for c in text:
        if "0" <= c <= "9":
            value = value * 10 + int(c)
            scale += seen
        elif c == ".":
            seen = True
    return (-value if negative else value), scale


def f_random(m: Any, args: list[Any]) -> V.Number:
    seed = getattr(m, "_seed", 1)
    if args:
        seed = m.integer(args[0])
    seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
    m._seed = seed
    return seed * 10**9 // 0x80000000, 9


def f_length(m: Any, args: list[Any]) -> V.Number:
    a = args[0]
    return (a.size if isinstance(a, Field) else len(m.text(a))), 0


def f_trim(m: Any, args: list[Any]) -> bytes:
    text = m.text(args[0])
    side = args[1].value if len(args) > 1 and isinstance(args[1], Str) else ""
    text = text.lstrip() if side == "LEADING" else text.rstrip() if side == "TRAILING" else text.strip()
    return text


def f_substitute(m: Any, args: list[Any]) -> bytes:
    text = m.text(args[0])
    pairs = [(m.text(a), m.text(b)) for a, b in zip(args[1::2], args[2::2])]
    out, k = bytearray(), 0
    while k < len(text):
        for old, new in pairs:
            if old and text.startswith(old, k):
                out += new
                k += len(old)
                break
        else:
            out.append(text[k])
            k += 1
    return bytes(out)


def f_current_date(m: Any, args: list[Any]) -> bytes:
    return (m.now("DATE YYYYMMDD") + m.now("TIME") + "+0000").encode()


def f_test_date(m: Any, args: list[Any]) -> V.Number:
    n = m.integer(args[0])
    y, mo, d = n // 10000, n // 100 % 100, n % 100
    if not 1601 <= y <= 9999:
        return 1, 0
    if not 1 <= mo <= 12:
        return 2, 0
    try:
        date(y, mo, d)
    except ValueError:
        return 3, 0
    return 0, 0


def f_test_numval(m: Any, args: list[Any]) -> V.Number:
    text = m.text(args[0]).decode("latin-1")
    return (0 if re.fullmatch(NUMBER_TEXT, text, re.IGNORECASE) else 1), 0


def f_test_numval_c(m: Any, args: list[Any]) -> V.Number:
    text = m.text(args[0]).decode("latin-1")
    currency = re.escape(m.text(args[1]).decode("latin-1").strip() if len(args) > 1 else m.inst.program.currency)
    digits = r"(\d[\d,]*(\.\d*)?|\.\d+)"
    pattern = rf"\s*[+-]?\s*({currency})?\s*{digits}\s*|\s*({currency})?\s*{digits}\s*(\+|-|CR|DB)?\s*"
    return (0 if re.fullmatch(pattern, text, re.IGNORECASE) else 1), 0


TABLE: dict[str, Callable[[Any, list[Any]], Any]] = {
    "ABS": lambda m, a: (abs(m.number(a[0])[0]), m.number(a[0])[1]),
    "ACOS": real(math.acos), "ASIN": real(math.asin), "ATAN": real(math.atan),
    "COS": real(math.cos), "SIN": real(math.sin), "TAN": real(math.tan),
    "LOG": real(math.log), "LOG10": real(math.log10), "EXP": real(math.exp),
    "EXP10": lambda m, a: V.power((10, 0), m.number(a[0])),
    "PI": lambda m, a: approx(Decimal("3.1415926535897932384626433832795029")),
    "E": lambda m, a: approx(Decimal("2.7182818284590452353602874713526625")),
    "SIGN": lambda m, a: ((m.number(a[0])[0] > 0) - (m.number(a[0])[0] < 0), 0),
    "ANNUITY": f_annuity, "PRESENT-VALUE": f_present_value,
    "CHAR": lambda m, a: bytes((max(0, min(255, m.integer(a[0]) - 1)),)),
    "ORD": lambda m, a: (m.text(a[0])[0] + 1, 0),
    "CURRENT-DATE": f_current_date, "WHEN-COMPILED": f_current_date,
    "DATE-OF-INTEGER": f_date_of_integer, "DAY-OF-INTEGER": f_day_of_integer,
    "INTEGER-OF-DATE": f_integer_of_date, "INTEGER-OF-DAY": f_integer_of_day,
    "TEST-DATE-YYYYMMDD": f_test_date, "TEST-NUMVAL": f_test_numval, "TEST-NUMVAL-C": f_test_numval_c,
    "FACTORIAL": f_factorial, "INTEGER": f_integer, "INTEGER-PART": f_integer_part,
    "FRACTION-PART": lambda m, a: V.sub(m.number(a[0]), f_integer_part(m, a)),
    "LENGTH": f_length, "BYTE-LENGTH": f_length,
    "LOWER-CASE": lambda m, a: m.text(a[0]).lower(), "UPPER-CASE": lambda m, a: m.text(a[0]).upper(),
    "REVERSE": lambda m, a: m.text(a[0])[::-1], "TRIM": f_trim, "SUBSTITUTE": f_substitute,
    "CONCATENATE": lambda m, a: b"".join(m.text(x) for x in a), "CONCAT": lambda m, a: b"".join(m.text(x) for x in a),
    "MAX": pick(1), "MIN": pick(-1), "ORD-MAX": ordinal(1), "ORD-MIN": ordinal(-1),
    "MEAN": f_mean, "MEDIAN": f_median, "MIDRANGE": f_midrange, "RANGE": f_range,
    "MOD": f_mod, "REM": f_rem, "NUMVAL": f_numval, "NUMVAL-C": f_numval_c, "NUMVAL-F": f_numval_c,
    "RANDOM": f_random, "SQRT": f_sqrt,
    "STANDARD-DEVIATION": lambda m, a: approx(CTX.sqrt(variance(m, a))),
    "VARIANCE": lambda m, a: approx(variance(m, a)),
    "SUM": lambda m, a: total(numbers(m, a)),
}
_ = (TEXT,)
