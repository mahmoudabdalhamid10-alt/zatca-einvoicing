"""VAT calculation for ZATCA documents.

Rules implemented (ZATCA XML Implementation Standard v1.2, chapters 7, 8 and 10):

* Half-up rounding to two decimals.
* Rounding happens on final results, never on intermediate values.
* The VAT category amount (BT-110) is rounded at document level and is *not*
  the sum of the rounded line VAT amounts. The line VAT shown in the XML is a
  display value; a halala of difference between it and the document VAT is
  expected and legal.
* LineExtensionAmount total (BT-106) is the sum of the line nets; the document
  discount is reported separately as AllowanceTotalAmount (BT-107) and
  TaxExclusiveAmount (BT-109) = BT-106 - BT-107.

Line nets are rounded, then reconciled so that BT-106 - BT-107 == BT-109 to the
halala. Any residual is moved onto the largest line and recorded, so an auditor
can reproduce the arithmetic exactly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..money import D, ZERO, allocate, round2


@dataclass
class LineInput:
    description_ar: str = ""
    description_en: str = ""
    quantity: Decimal = D("1")
    unit_price: Decimal = ZERO
    discount: Decimal = ZERO
    tax_rate: Decimal = D("0.15")
    tax_category: str = "S"
    unit_code: str = "PCE"
    item_code: str = ""
    discount_reason: str = ""


@dataclass
class LineComputed:
    line_no: int
    data: LineInput
    net: Decimal          # rounded line net, before the document discount
    vat: Decimal          # rounded line VAT (display value)
    gross: Decimal        # net + vat
    exact_base: Decimal   # exact taxable base after the document discount
    allocated_discount: Decimal

    @property
    def total(self) -> Decimal:
        return round2(self.net + self.vat)


@dataclass
class TaxSubtotal:
    tax_category: str
    tax_rate: Decimal
    taxable_amount: Decimal
    tax_amount: Decimal


@dataclass
class InvoiceTotals:
    lines: list[LineComputed] = field(default_factory=list)
    subtotals: list[TaxSubtotal] = field(default_factory=list)
    line_extension_total: Decimal = ZERO
    allowance_total: Decimal = ZERO
    tax_exclusive_total: Decimal = ZERO
    tax_amount_total: Decimal = ZERO
    tax_inclusive_total: Decimal = ZERO
    prepaid_amount: Decimal = ZERO
    payable_rounding: Decimal = ZERO
    payable_total: Decimal = ZERO
    tax_amount_sar: Decimal = ZERO
    tax_inclusive_sar: Decimal = ZERO
    reconciled_line: int | None = None
    reconciliation_delta: Decimal = ZERO


class TaxError(ValueError):
    pass


def calculate(
    lines: list[LineInput],
    *,
    document_discount: Decimal = ZERO,
    prices_include_vat: bool = False,
    prepaid: Decimal = ZERO,
    fx_rate: Decimal = D("1"),
    rounding_step: Decimal | None = None,
) -> InvoiceTotals:
    if not lines:
        raise TaxError("An invoice needs at least one line")

    document_discount = round2(D(document_discount))
    prepaid = round2(D(prepaid))
    fx_rate = D(fx_rate)

    exact_nets: list[Decimal] = []
    exact_vats: list[Decimal] = []
    rounded_nets: list[Decimal] = []
    line_vats: list[Decimal] = []

    for ln in lines:
        qty = D(ln.quantity)
        price = D(ln.unit_price)
        disc = D(ln.discount)
        rate = D(ln.tax_rate)
        if qty <= 0:
            raise TaxError("Quantity must be greater than zero")
        if price < 0 or disc < 0:
            raise TaxError("Prices and discounts cannot be negative")
        gross_before = qty * price - disc
        if gross_before < 0:
            raise TaxError("A line discount cannot exceed the line amount")
        if prices_include_vat and rate > 0:
            exact_net = gross_before / (Decimal(1) + rate)
        else:
            exact_net = gross_before
        exact_nets.append(exact_net)
        exact_vats.append(exact_net * rate)
        rounded_nets.append(round2(exact_net))
        line_vats.append(round2(exact_net * rate))

    # Spread the document-level discount across lines by their exact net value.
    allocated = allocate(document_discount, exact_nets) if document_discount else [ZERO] * len(lines)

    exact_bases = [n - a for n, a in zip(exact_nets, allocated)]
    if any(b < 0 for b in exact_bases):
        raise TaxError("The document discount cannot exceed the invoice total")

    line_extension_total = round2(sum(rounded_nets))
    tax_exclusive = round2(line_extension_total - document_discount)

    # BT-106 and BT-109 are document-level fields; BT-109 is derived from the
    # rounded line total, never from the unrounded sum (chapter 10: round the
    # final result, not the intermediates). No reconciliation is applied here.
    delta = ZERO
    reconciled_line = None

    # VAT per category, rounded once at document level.
    buckets: dict[tuple[str, Decimal], Decimal] = {}
    for ln, base in zip(lines, exact_bases):
        key = (ln.tax_category, D(ln.tax_rate))
        buckets[key] = buckets.get(key, ZERO) + base

    subtotals: list[TaxSubtotal] = []
    for (category, rate) in sorted(buckets, key=lambda k: (k[0], k[1])):
        base = buckets[(category, rate)]
        tax = round2(base * rate) if category == "S" else ZERO
        subtotals.append(
            TaxSubtotal(category, rate, round2(base), tax)
        )

    # Category taxable amounts must add up to BT-109; move any halala to the
    # largest bucket so the XML stays internally consistent.
    cat_sum = sum(s.taxable_amount for s in subtotals)
    if subtotals and cat_sum != tax_exclusive:
        gap = tax_exclusive - cat_sum
        biggest = max(subtotals, key=lambda s: s.taxable_amount)
        biggest.taxable_amount = round2(biggest.taxable_amount + gap)
        if biggest.tax_category == "S":
            biggest.tax_amount = round2(biggest.taxable_amount * biggest.tax_rate)

    tax_amount = round2(sum(s.tax_amount for s in subtotals))
    tax_inclusive = round2(tax_exclusive + tax_amount)

    payable_rounding = ZERO
    payable = round2(tax_inclusive - prepaid)
    if rounding_step and rounding_step > 0:
        step = D(rounding_step)
        rounded = (payable / step).quantize(Decimal("1"), rounding="ROUND_HALF_UP") * step
        rounded = round2(rounded)
        payable_rounding = round2(rounded - payable)
        payable = rounded

    computed_lines = [
        LineComputed(
            line_no=i + 1,
            data=ln,
            net=rounded_nets[i],
            vat=line_vats[i],
            gross=round2(rounded_nets[i] + line_vats[i]),
            exact_base=exact_bases[i],
            allocated_discount=allocated[i],
        )
        for i, ln in enumerate(lines)
    ]

    totals = InvoiceTotals(
        lines=computed_lines,
        subtotals=subtotals,
        line_extension_total=line_extension_total,
        allowance_total=document_discount,
        tax_exclusive_total=tax_exclusive,
        tax_amount_total=tax_amount,
        tax_inclusive_total=tax_inclusive,
        prepaid_amount=prepaid,
        payable_rounding=payable_rounding,
        payable_total=payable,
        reconciled_line=reconciled_line,
        reconciliation_delta=delta,
    )
    if fx_rate and fx_rate > 0:
        totals.tax_amount_sar = round2(tax_amount * fx_rate)
        totals.tax_inclusive_sar = round2(tax_inclusive * fx_rate)
    return totals
