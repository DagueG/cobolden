"""Reading and writing field contents, the way libcob does it.

Numbers are pairs ``(value, scale)`` of Python integers: 12.34 is (1234, 2).
Nothing here is a float, except COMP-1 and COMP-2 storage itself.
"""

from __future__ import annotations

import struct
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .layout import AEDIT, ALNUM, ALPHA, FLOAT, GROUP, INDEX, NEDIT, NUM, POINTER, Type

Number = tuple[int, int]
POW10 = [10**k for k in range(200)]
MAX_DIGITS = 38


def pow10(k: int) -> int:
    return POW10[k] if k < 200 else 10**k


class DivideByZero(ArithmeticError):
    pass


# --------------------------------------------------------------------------
# Decimal arithmetic
# --------------------------------------------------------------------------


def align(a: Number, b: Number) -> tuple[int, int, int]:
    (x, sx), (y, sy) = a, b
    if sx < sy:
        return x * pow10(sy - sx), y, sy
    if sy < sx:
        return x, y * pow10(sx - sy), sx
    return x, y, sx


def add(a: Number, b: Number) -> Number:
    x, y, s = align(a, b)
    return x + y, s


def sub(a: Number, b: Number) -> Number:
    x, y, s = align(a, b)
    return x - y, s


def mul(a: Number, b: Number) -> Number:
    return a[0] * b[0], a[1] + b[1]


def tdiv(x: int, y: int) -> int:
    q = abs(x) // abs(y)
    return q if (x < 0) == (y < 0) else -q


def div(a: Number, b: Number) -> Number:
    if b[0] == 0:
        raise DivideByZero
    if a[0] == 0:
        return 0, 0
    scale = a[1] - b[1]
    shift = MAX_DIGITS + (-scale if scale < 0 else 0)
    return tdiv(a[0] * pow10(shift), b[0]), scale + shift


def power(a: Number, b: Number) -> Number:
    base, exponent = normalize(a), normalize(b)
    if exponent[1] <= 0:
        n = exponent[0] * pow10(-exponent[1])
        if n == 0:
            return 1, 0
        if base[0] == 0:
            if n < 0:
                raise DivideByZero
            return 0, 0
        if n > 0 and n * len(str(abs(base[0]))) < 20000:
            return base[0] ** n, base[1] * n
        if n < 0 and -n * len(str(abs(base[0]))) < 20000:
            return div((1, 0), (base[0] ** -n, base[1] * -n))
    if base[0] == 0:
        return 0, 0
    if base[0] < 0:
        raise DivideByZero
    from decimal import Context, Overflow

    ctx = Context(prec=60)
    try:
        result = ctx.power(to_decimal(base), to_decimal(exponent))
    except Overflow:
        raise DivideByZero from None  # a size error as well
    if result.adjusted() > 150:
        raise DivideByZero
    result = result.quantize(Decimal(1).scaleb(-MAX_DIGITS), context=Context(prec=200), rounding=ROUND_HALF_UP)
    return from_decimal(result)


def compare(a: Number, b: Number) -> int:
    x, y, _ = align(a, b)
    return (x > y) - (x < y)


def normalize(a: Number) -> Number:
    v, s = a
    while s > 0 and v % 10 == 0:
        v //= 10
        s -= 1
        if v == 0:
            return 0, 0
    return v, s


def to_decimal(a: Number) -> Decimal:
    return Decimal(a[0]).scaleb(-a[1]) if abs(a[0]) < 10**27 else Decimal(f"{a[0]}E{-a[1]}")


def from_decimal(d: Decimal) -> Number:
    sign, digits, exponent = d.as_tuple()
    value = int("".join(map(str, digits)) or "0")
    if exponent > 0:  # type: ignore[operator]
        value *= pow10(exponent)  # type: ignore[arg-type]
        exponent = 0
    return (-value if sign else value), -exponent  # type: ignore[operator]


def rescale(a: Number, scale: int, rounded: Any = False) -> int:
    """Value of ``a`` as an integer count of 10**-scale, truncated or rounded
    half away from zero ("even": a mistake other languages invite)."""
    v, s = a
    if s <= scale:
        return v * pow10(scale - s)
    unit = pow10(s - scale)
    if rounded:
        half = unit // 2
        if rounded == "even" and abs(v) % unit == half and abs(v) // unit % 2 == 0:
            return tdiv(v, unit)
        v = v + half if v >= 0 else v - half
    return tdiv(v, unit)


# --------------------------------------------------------------------------
# Raw storage
# --------------------------------------------------------------------------

_NEGATIVE = {0x70 + d: 0x30 + d for d in range(10)}
# IBM overpunch, as found in data files converted from EBCDIC.
_OVERPUNCH = {ord(c): (0x30 + d, 1) for d, c in enumerate("{ABCDEFGHI")}
_OVERPUNCH |= {ord(c): (0x30 + d, -1) for d, c in enumerate("}JKLMNOPQR")}


def display_digits(raw: bytes, t: Type) -> tuple[bytes, int]:
    """Digits (as stored) and sign of a DISPLAY number."""
    if not t.signed or not raw:
        return raw, 1
    if t.sign_separate:
        mark = raw[0] if t.sign_leading else raw[-1]
        return (raw[1:] if t.sign_leading else raw[:-1]), (-1 if mark == 0x2D else 1)
    at = 0 if t.sign_leading else len(raw) - 1
    c = raw[at]
    if 0x30 <= c <= 0x39:
        return raw, 1
    if c in _NEGATIVE:
        return raw[:at] + bytes((_NEGATIVE[c],)) + raw[at + 1 :], -1
    if c in _OVERPUNCH:
        digit, sign = _OVERPUNCH[c]
        return raw[:at] + bytes((digit,)) + raw[at + 1 :], sign
    return raw, 1


def _digits_value(digits: bytes) -> int:
    if digits.isdigit():
        return int(digits)
    value = 0
    for c in digits:
        value = value * 10 + (c - 0x30 if 0x30 <= c <= 0x39 else (c & 0x0F) if (c & 0x0F) < 10 and c > 0x39 else 0)
    return value


def read_number(raw: bytes, t: Type) -> Number:
    kind, usage = t.kind, t.usage
    if kind == NUM:
        if usage == "DISPLAY":
            digits, sign = display_digits(raw, t)
            return sign * _digits_value(digits), t.scale
        if usage == "COMP":
            return int.from_bytes(raw, "big", signed=t.signed), t.scale
        if usage == "COMP-5":
            return int.from_bytes(raw, "little", signed=t.signed), t.scale
        if usage == "COMP-3":
            text = raw.hex()
            body, mark = text[:-1], text[-1]
            value = int(body) if body.isdigit() else sum(min(int(c, 16), 9) * 10**k for k, c in enumerate(reversed(body)))
            return (-value if mark in "db" else value), t.scale
    if kind in (INDEX, POINTER):
        return int.from_bytes(raw, "little", signed=kind == INDEX), 0
    if kind == FLOAT:
        value = struct.unpack("<f" if usage == "COMP-1" else "<d", raw)[0]
        if value != value or value in (float("inf"), float("-inf")):
            return 0, 0
        return from_decimal(Decimal(repr(value) if usage == "COMP-2" else format(value, ".9g")))
    if kind == NEDIT:
        return deedit(raw, t)
    return text_number(raw)


def valid(raw: bytes, t: Type) -> bool:
    """Do these bytes hold a number of this type?"""
    if t.kind != NUM:
        return True
    if t.usage == "DISPLAY":
        return display_digits(raw, t)[0].isdigit()
    if t.usage == "COMP-3":
        text = raw.hex()
        return text[:-1].isdigit() and text[-1] in "cdfabe" and (t.digits % 2 == 1 or len(text) > t.digits + 2 or text[0] == "0")
    return True


def loose_number(raw: bytes, t: Type) -> Number:
    """What libcob makes of a DISPLAY field without digits: each character
    counts for its distance to "0"."""
    digits, sign = display_digits(raw, t)
    value = 0
    for c in digits:
        value = value * 10 + c - 0x30
    return sign * value, t.scale


def is_negative(raw: bytes, t: Type) -> bool:
    """Sign as stored, so that negative zero is seen."""
    if t.kind == NUM and t.usage == "DISPLAY":
        return display_digits(raw, t)[1] < 0
    if t.kind == NUM and t.usage == "COMP-3":
        return raw[-1] & 0x0F in (0x0D, 0x0B)
    return read_number(raw, t)[0] < 0


def text_number(raw: bytes) -> Number:
    """Alphanumeric contents used as a number."""
    value = scale = 0
    sign, point = 1, False
    for c in raw:
        if 0x30 <= c <= 0x39:
            value = value * 10 + c - 0x30
            scale += point
        elif c in (0x2E,):
            point = True
        elif c == 0x2D:
            sign = -1
    return sign * value, scale


def deedit(raw: bytes, t: Type) -> Number:
    point = ord(",") if t.comma else ord(".")
    value = scale = 0
    seen = negative = False
    for c in raw:
        if 0x30 <= c <= 0x39:
            value = value * 10 + c - 0x30
            scale += seen
        elif c == point:
            seen = True
        elif c == 0x2D:
            negative = True
    if raw.endswith((b"CR", b"DB")):
        negative = True
    if not seen and t.scale:
        scale = t.scale
    return (-value if negative else value), scale


def write_display(value: int, negative: bool, size: int, t: Type) -> bytes:
    """``value`` is the magnitude, already cut to the number of digits."""
    digits = b"%0*d" % (size - (1 if t.sign_separate else 0), value) if size else b""
    if not t.signed:
        return digits
    if t.sign_separate:
        mark = b"-" if negative else b"+"
        return mark + digits if t.sign_leading else digits + mark
    if negative:
        at = 0 if t.sign_leading else len(digits) - 1
        return digits[:at] + bytes((digits[at] + 0x40,)) + digits[at + 1 :]
    return digits


def write_number(a: Number, size: int, t: Type, rounded: bool = False, keep: bool = False,
                 negative: bool | None = None) -> bytes | None:
    """Encode ``a``. With ``keep`` (ON SIZE ERROR), returns None when the
    value does not fit. ``negative`` forces the sign, for negative zero."""
    kind, usage = t.kind, t.usage
    if kind == FLOAT:
        value = float(to_decimal(a))
        try:
            return struct.pack("<f" if usage == "COMP-1" else "<d", value)
        except OverflowError:
            return None if keep else bytes(size)
    if kind in (INDEX, POINTER):
        return (rescale(a, 0) & ((1 << (8 * size)) - 1)).to_bytes(size, "little")
    if kind == NEDIT:
        value = rescale(a, t.scale, rounded)
        if keep and abs(value) >= pow10(t.digits):
            return None
        return edit(value, value < 0 if negative is None else negative, t)
    if kind != NUM:
        text = str(abs(rescale(a, 0, rounded))).encode()
        return text[:size].ljust(size)
    value = rescale(a, t.scale, rounded)
    sign = value < 0 if negative is None else negative
    magnitude = abs(value)
    if usage == "DISPLAY":
        digits = size - (1 if t.sign_separate else 0)
        if magnitude >= pow10(digits):
            if keep:
                return None
            magnitude %= pow10(digits)
        return write_display(magnitude, sign, size, t)
    if usage == "COMP-3":
        digits = t.symbols.count("9")
        if magnitude >= pow10(digits):
            if keep:
                return None
            magnitude %= pow10(digits)
        mark = ("d" if sign else "c") if t.signed else "f"
        return bytes.fromhex(f"{magnitude:0{2 * size - 1}d}{mark}")
    # binary
    bits = 8 * size
    if not t.signed and value < 0:
        if keep:
            return None
        value = -value if t.truncate else value
        magnitude = abs(value)
    if t.truncate:
        if magnitude >= pow10(t.digits):
            if keep:
                return None
            magnitude %= pow10(t.digits)
            value = -magnitude if value < 0 else magnitude
    elif not (-(1 << (bits - 1)) <= value < (1 << (bits - 1)) if t.signed else 0 <= value < (1 << bits)):
        if keep:
            return None
    value &= (1 << bits) - 1
    return value.to_bytes(size, "big" if usage == "COMP" else "little")


# --------------------------------------------------------------------------
# Numeric editing
# --------------------------------------------------------------------------


def edit(value: int, negative: bool, t: Type) -> bytes:
    """Edit a count of 10**-scale units into the picture of ``t``."""
    symbols = t.symbols
    size = sum(1 for c in symbols if c not in "VPS")
    value = abs(value)
    places = t.digits + min(t.scale, 0)  # trailing P positions hold no digit
    digits = str(value % pow10(places)).rjust(places, "0") if places else ""
    value = int(digits) if digits else 0
    if value == 0 and negative:
        negative = False
    if t.blank_zero and value == 0:
        return b" " * size
    if t.kind == NEDIT and set(symbols) <= set("SV9P"):
        return digits[-size:].encode()
    floating = next((c for c in "+-$" if symbols.count(c) > 1), "")
    # Everything suppressible and zero gives blanks or asterisks.
    has_nine = "9" in symbols
    star = "*" in symbols
    if value == 0 and not has_nine and (floating or "Z" in symbols or star):
        if star:
            return "".join("." if c == "." else "*" for c in symbols if c not in "VPS").encode() if not t.comma else (
                "".join("," if c == "." else "*" for c in symbols if c not in "VPS").encode())
        return b" " * size
    out: list[str] = []
    k = 0  # next digit
    suppressing = True
    first_float = True
    last_float = -1  # where the floating sign goes
    pad = "*" if star else " "
    after_point = False
    point = "," if t.comma else "."
    comma = "." if t.comma else ","
    float_text = {"+": "-" if negative else "+", "-": "-" if negative else " ", "$": t.currency}
    i = 0
    n = len(symbols)
    while i < n:
        c = symbols[i]
        if c in "VS":
            if c == "V":
                after_point = True
                if suppressing and not (floating and first_float):
                    suppressing = suppressing and False
            i += 1
            continue
        if c == "P":
            k += 1 if t.scale > 0 else 0
            i += 1
            continue
        if c == "." :
            after_point = True
            if suppressing and (floating or "Z" in symbols or star):
                suppressing = False
            out.append(point)
        elif c == "9":
            suppressing = False
            out.append(digits[k])
            k += 1
        elif c in "Z*":
            d = digits[k]
            k += 1
            if suppressing and d == "0" and not after_point:
                out.append(pad)
            else:
                suppressing = False
                out.append(d)
        elif c == floating:
            if first_float:
                first_float = False
                last_float = len(out)
                out.append(" ")
            else:
                d = digits[k]
                k += 1
                if suppressing and d == "0" and not after_point:
                    last_float = len(out)
                    out.append(" ")
                else:
                    suppressing = False
                    out.append(d)
        elif c in "+-":
            out.append(float_text[c])
        elif c == "$":
            out.append(t.currency)
        elif c == ",":
            if suppressing and (floating and not first_float or "Z" in symbols[:i] or "*" in symbols[:i]):
                if floating:
                    last_float = len(out)
                out.append(pad)
            else:
                out.append(comma)
        elif c == "B":
            if suppressing and star and "*" in symbols[:i]:
                out.append("*")
            else:
                if suppressing and floating and not first_float:
                    last_float = len(out)
                out.append(" ")
        elif c in "0/":
            if suppressing and (floating and not first_float or "Z" in symbols[:i] or "*" in symbols[:i]):
                if floating:
                    last_float = len(out)
                out.append(pad)
            else:
                out.append(c)
        elif c in "cd":
            text = "CR" if c == "c" else "DB"
            out.append(text if negative else "  ")
            i += 1
        i += 1
    if floating and last_float >= 0:
        out[last_float] = float_text[floating]
    return "".join(out).encode("latin-1")


def edit_text(raw: bytes, t: Type) -> bytes:
    """Alphanumeric editing: B, 0 and / are inserted."""
    out = bytearray()
    k = 0
    for c in t.symbols:
        if c in "XA9":
            out += raw[k : k + 1] or b" "
            k += 1
        else:
            out += b" " if c == "B" else c.encode()
    return bytes(out)


# --------------------------------------------------------------------------
# DISPLAY output
# --------------------------------------------------------------------------


def shown(raw: bytes, t: Type, pretty: bool = True) -> bytes:
    """What DISPLAY prints for a field."""
    if t.kind == NUM:
        if t.usage == "DISPLAY" and not t.signed and not t.scale:
            return raw
        value, scale = read_number(raw, t)
        negative = is_negative(raw, t)
        digits = t.digits
        if t.usage in ("COMP", "COMP-5") and not t.truncate:
            digits = {1: 3, 2: 5, 4: 10, 8: 19 if t.signed else 20}[len(raw)]
        if t.scale < 0:
            text = str(abs(value) * pow10(-t.scale)).rjust(digits, "0")
        else:
            text = str(abs(value)).rjust(digits, "0")
        if t.scale > 0 and pretty:
            text = text.rjust(t.scale, "0")
            text = text[: len(text) - t.scale] + ("," if t.comma else ".") + text[len(text) - t.scale :]
        if t.signed:
            mark = "-" if negative else "+"
            trailing = not t.sign_leading and (t.sign_separate or (not pretty and t.usage == "DISPLAY"))
            text = text + mark if trailing else mark + text
        return text.encode()
    if t.kind == INDEX:
        value = read_number(raw, t)[0]
        return f"{'-' if value < 0 else '+'}{abs(value):09d}".encode()
    if t.kind == POINTER:
        return b"0x" + raw[::-1].hex().encode()
    if t.kind == FLOAT:
        value = struct.unpack("<f" if t.usage == "COMP-1" else "<d", raw)[0]
        return format(value, ".8g" if t.usage == "COMP-1" else ".16g").encode()
    return raw


__all__ = [name for name in dir() if not name.startswith("__")]
_ = (AEDIT, ALNUM, ALPHA, GROUP)
