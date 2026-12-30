"""Exact decimal money helpers.

ZATCA's XML Implementation Standard (v1.2, chapter 10) requires half-up rounding
to two decimals, applied to final calculation results, and requires the VAT
category amount to be rounded at document level rather than summed from
rounded line VAT amounts. Everything here is Decimal; floats are never used.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")
ZERO = Decimal("0")


def D(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        # Only reached for values that came from JSON/UI; normalise via str.
        return Decimal(str(value))
    return Decimal(value)


def round2(value) -> Decimal:
    """Half-up rounding to two decimals (ZATCA chapter 10)."""
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def round4(value) -> Decimal:
    return D(value).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def fmt(value) -> str:
    """Two-decimal string for XML and UI."""
    return str(round2(value))


def fmt_rate(value) -> str:
    """Exchange rates keep four decimals; VAT percentages two."""
    return str(round4(value))


def allocate(total_to_allocate: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``total_to_allocate`` across ``weights`` with the largest-remainder
    method, so the parts add back to the total exactly.

    Used to spread a document-level discount across invoice lines. Without this
    the sum of rounded line amounts can drift a halala away from the document
    total and break BR-CO-10.
    """
    total = round2(total_to_allocate)
    weight_sum = sum(weights)
    if weight_sum == 0 or total == 0:
        return [ZERO for _ in weights]

    raw = [total * (w / weight_sum) for w in weights]
    parts = [round2(r) for r in raw]
    residual = total - sum(parts)
    if residual != 0:
        # Hand the leftover halalas to the largest fractional remainders.
        order = sorted(
            range(len(raw)), key=lambda i: (raw[i] - parts[i]), reverse=True
        )
        step = CENT if residual > 0 else -CENT
        i = 0
        while residual != 0 and i < len(order) * 4:
            idx = order[i % len(order)]
            if parts[idx] + step >= 0:
                parts[idx] += step
                residual -= step
            i += 1
    return parts
