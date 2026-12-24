"""LATEFEE in Python. Files are plain fixed records, as cobolden gives them."""
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

CENT = Decimal("0.01")


def unpack(raw: bytes, scale: int = 2) -> Decimal:
    text = raw.hex()
    value = Decimal(int(text[:-1])).scaleb(-scale)
    return -value if text[-1] in "bd" else value


def pack(value: Decimal, size: int, scale: int = 2) -> bytes:
    digits = int(abs(value).scaleb(scale))
    return bytes.fromhex(f"{digits:0{size * 2 - 1}d}" + ("d" if value < 0 else "c"))


def cut(value: Decimal, digits: int) -> Decimal:
    """What a COBOL field keeps: the highest digits go when there are too many."""
    return (abs(value) % 10**digits).copy_sign(value)


def edited(value: Decimal) -> bytes:
    """PIC ZZ,ZZ9.99-"""
    text = f"{abs(value):,.2f}"
    return (text.rjust(9) + ("-" if value < 0 else " ")).encode()


def rate_for(days: int, preferred: bool) -> Decimal:
    if days <= 5 and preferred:
        return Decimal(0)
    if days <= 30:
        return Decimal("0.0125")
    if days <= 90:
        return Decimal("0.0350")
    return Decimal("0.0800")


def fee_for(amount: Decimal, days: int, preferred: bool, branch: bool) -> Decimal:
    if days == 0:
        return Decimal(0)
    rate = rate_for(days, preferred)
    fee = cut((amount * rate).quantize(CENT, ROUND_HALF_UP), 5)
    if fee < 5 and rate > 0:
        fee = Decimal(5)
    if branch:
        fee += Decimal("1.50")
    return cut(fee, 5)


def main() -> int:
    payments, loans = Path("PAYMENTS"), Path("LOANS")
    if not payments.exists() or not loans.exists():
        status = ["00" if p.exists() else "35" for p in (payments, loans)]
        print("CANNOT OPEN", *status)
        return 12
    data = loans.read_bytes()
    book = {data[k : k + 6]: data[k : k + 19] for k in range(0, len(data), 19)}
    notices = bytearray()
    read = refused = 0
    rows = payments.read_bytes()
    for k in range(0, len(rows), 15):
        row = rows[k : k + 15]
        read += 1
        key, amount, days, channel = row[:6], unpack(row[6:11]), int(row[11:14]), row[14:15]
        loan = book.get(key)
        reason = b"UNKNOWN LOAN" if loan is None else b"AMOUNT IS NOT POSITIVE" if amount <= 0 else b""
        if reason:
            refused += 1
            notices += key + reason.ljust(24) + edited(Decimal(0))
            continue
        fee = fee_for(amount, days, loan[6:7] == b"P", channel == b"B")
        count = int(loan[17:19])
        if fee > 0:
            count = min(count + 1, 99)
            notices += key + b"LATE FEE CHARGED".ljust(24) + edited(fee)
        balance = cut(cut(unpack(loan[7:13]) - amount, 9) + fee, 9)  # two statements, two cuts
        fees = cut(unpack(loan[13:17]) + fee, 5)
        book[key] = loan[:7] + pack(balance, 6) + pack(fees, 4) + b"%02d" % count
    loans.write_bytes(b"".join(book[k] for k in sorted(book)))
    Path("NOTICES").write_bytes(notices)
    print(f"READ    {read:05d}")
    print(f"REFUSED {refused:05d}")
    return 4 if refused else 0


sys.exit(main())
