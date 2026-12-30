"""VAT arithmetic, including the document-level rounding rule."""
from decimal import Decimal as D

import pytest

from app.services import tax


def line(qty, price, rate="0.15", discount="0", category="S"):
    return tax.LineInput(quantity=D(qty), unit_price=D(price), tax_rate=D(rate),
                         discount=D(discount), tax_category=category)


def test_single_line_standard_rate():
    totals = tax.calculate([line("2", "1000.00")])
    assert totals.line_extension_total == D("2000.00")
    assert totals.tax_amount_total == D("300.00")
    assert totals.tax_inclusive_total == D("2300.00")
    assert totals.payable_total == D("2300.00")


def test_vat_is_rounded_once_at_document_level_not_per_line():
    """BR-KSA rounding rule: BT-110 is not the sum of rounded line VAT amounts."""
    lines = [line("1", "33.333") for _ in range(3)]
    totals = tax.calculate(lines)
    per_line = [l.vat for l in totals.lines]
    assert per_line == [D("5.00"), D("5.00"), D("5.00")]          # 4.99995 rounded each
    assert sum(per_line) == D("15.00")
    # BT-106 is the sum of the rounded line nets (99.99); the VAT category
    # amount is computed from the exact base (99.999 * 0.15 = 14.99985) and
    # rounded once -> 15.00. The one-halala gap between the two is the
    # documented behaviour, not a bug.
    assert totals.tax_exclusive_total == D("99.99")
    assert totals.tax_amount_total == D("15.00")


def test_document_level_vat_differs_from_summed_lines_when_it_should():
    lines = [line("1", "0.10") for _ in range(10)]      # each line VAT 0.015 -> 0.02
    totals = tax.calculate(lines)
    assert sum(l.vat for l in totals.lines) == D("0.20")
    assert totals.tax_amount_total == D("0.15")          # 1.00 * 0.15 exactly


def test_half_up_rounding():
    totals = tax.calculate([line("1", "123.455")])
    assert totals.tax_exclusive_total == D("123.46")     # half up, not banker's
    totals = tax.calculate([line("1", "123.454")])
    assert totals.tax_exclusive_total == D("123.45")


def test_line_discount_reduces_the_taxable_base():
    totals = tax.calculate([line("1", "1000.00", discount="100.00")])
    assert totals.tax_exclusive_total == D("900.00")
    assert totals.tax_amount_total == D("135.00")


def test_document_discount_is_allocated_and_totals_stay_consistent():
    lines = [line("1", "1000.00"), line("1", "500.00"), line("1", "250.00")]
    totals = tax.calculate(lines, document_discount=D("175.00"))
    assert totals.allowance_total == D("175.00")
    assert totals.line_extension_total == D("1750.00")
    assert totals.tax_exclusive_total == D("1575.00")
    assert totals.tax_amount_total == D("236.25")
    assert sum(l.allocated_discount for l in totals.lines) == D("175.00")
    assert round(sum(l.net for l in totals.lines) - totals.allowance_total, 2) == totals.tax_exclusive_total


def test_allocation_survives_awkward_splits():
    lines = [line("1", "100.00"), line("1", "100.00"), line("1", "100.00")]
    totals = tax.calculate(lines, document_discount=D("100.00"))
    parts = [l.allocated_discount for l in totals.lines]
    assert sum(parts) == D("100.00")
    assert parts == [D("33.34"), D("33.33"), D("33.33")]


def test_prices_include_vat_back_calculates_the_base():
    totals = tax.calculate([line("1", "115.00")], prices_include_vat=True)
    assert totals.tax_exclusive_total == D("100.00")
    assert totals.tax_amount_total == D("15.00")
    assert totals.payable_total == D("115.00")


def test_zero_rated_and_exempt_categories_carry_no_tax():
    totals = tax.calculate([line("1", "1000.00", rate="0", category="Z"),
                            line("1", "500.00", rate="0", category="E")])
    assert totals.tax_amount_total == D("0.00")
    assert {s.tax_category for s in totals.subtotals} == {"Z", "E"}


def test_prepaid_amount_and_cash_rounding():
    totals = tax.calculate([line("1", "1000.00")], prepaid=D("500.00"), rounding_step=D("0.05"))
    assert totals.tax_inclusive_total == D("1150.00")
    assert totals.payable_total == D("650.00")
    assert totals.payable_rounding == D("0.00")


def test_fx_conversion_of_tax_for_foreign_currency():
    totals = tax.calculate([line("1", "1000.00")], fx_rate=D("3.75"))
    assert totals.tax_amount_total == D("150.00")
    assert totals.tax_amount_sar == D("562.50")


@pytest.mark.parametrize("bad", [line("0", "10"), line("1", "-1"), line("1", "10", discount="20")])
def test_invalid_lines_are_rejected(bad):
    with pytest.raises(tax.TaxError):
        tax.calculate([bad])


def test_document_discount_cannot_exceed_the_total():
    with pytest.raises(tax.TaxError):
        tax.calculate([line("1", "10.00")], document_discount=D("20.00"))
