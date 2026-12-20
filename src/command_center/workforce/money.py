"""Rupee amounts: checked input, exact rounding, Indian grouping and amounts in words."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any


def number(raw: Any, label: str, errors: list[str], *, top: Decimal, places: int) -> Decimal:
    try:
        n = Decimal(str(raw).strip().replace(",", ""))
    except InvalidOperation:
        n = Decimal("NaN")
    if not n.is_finite() or n < 0 or n > top:
        errors.append(f"{label}: enter a number from 0 to {top:,f}")
        return Decimal(0)
    if n != round(n, places):
        errors.append(f"{label}: at most {places} decimal places")
    return n


def rounded(n: Decimal) -> Decimal:
    return n.quantize(Decimal("0.01"), ROUND_HALF_UP)


def plain(n: Decimal) -> str:
    return f"{n.normalize():f}"


def inr(n: Decimal) -> str:
    """1234567.5 -> 12,34,567.50 (Indian grouping)."""
    whole, paise = f"{rounded(n):.2f}".split(".")
    head, groups = whole[:-3], [whole[-3:]]
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(groups) + "." + paise


_ONES = ("", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve",
         "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen")
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")


def _words(n: int) -> str:
    for size, name in ((10_000_000, "Crore"), (100_000, "Lakh"), (1000, "Thousand"), (100, "Hundred")):
        if n >= size:
            return f"{_words(n // size)} {name} {_words(n % size)}".strip()
    return _ONES[n] if n < 20 else f"{_TENS[n // 10]} {_ONES[n % 10]}".strip()


def in_words(n: Decimal) -> str:
    rupees, paise = divmod(int(rounded(n) * 100), 100)
    return f"Rupees {_words(rupees) or 'Zero'}" + (f" and {_words(paise)} Paise" if paise else "") + " Only"
