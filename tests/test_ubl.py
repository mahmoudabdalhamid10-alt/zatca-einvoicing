"""UBL 2.1 structure and the ZATCA business rules the generator must satisfy."""
from decimal import Decimal as D

import pytest
from lxml import etree

from app.services import hashing, qr, signing, tax, ubl


def build_doc(**overrides):
    totals = tax.calculate([
        tax.LineInput(description_ar="خدمة", quantity=D("2"), unit_price=D("500.00")),
        tax.LineInput(description_ar="بند مخفض", quantity=D("1"), unit_price=D("250.00"),
                      discount=D("25.00")),
    ])
    doc = ubl.UblDocument(
        number="INV-2026-0007", uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", icv=7,
        issue_date=__import__("datetime").date(2026, 12, 30), issue_time="09:15:00",
        seller=ubl.Party(name_ar="شركة الندى للتجارة", name_en="Al Nada Trading Co.",
                         vat_number="310123456700003", crn="1010123456", street="طريق الملك فهد",
                         building="7453", district="العليا", city="الرياض", postal_code="12244"),
        buyer=ubl.Party(name_ar="شركة البناء الحديث", name_en="Modern Build Co.",
                        vat_number="311234567800003", street="شارع الأمير سلطان",
                        building="2211", district="الملز", city="الرياض", postal_code="11432"),
        previous_hash=hashing.PIH_FIRST, qr_payload="BASE64QR",
    )
    doc.lines = [
        ubl.UblLine(id=i + 1, name=l.data.description_ar, quantity=l.data.quantity,
                    unit_code="PCE", line_extension=l.net, vat_amount=l.vat,
                    tax_category="S", tax_rate=D("0.15"), unit_price=l.data.unit_price,
                    discount=l.data.discount)
        for i, l in enumerate(totals.lines)
    ]
    doc.tax_subtotals = [ubl.UblTaxSubtotal(s.tax_category, s.tax_rate, s.taxable_amount, s.tax_amount)
                         for s in totals.subtotals]
    doc.line_extension_total = totals.line_extension_total
    doc.allowance_total = totals.allowance_total
    doc.tax_exclusive_total = totals.tax_exclusive_total
    doc.tax_amount_total = totals.tax_amount_total
    doc.tax_inclusive_total = totals.tax_inclusive_total
    doc.payable_total = totals.payable_total
    doc.tax_amount_sar = totals.tax_amount_sar
    for key, value in overrides.items():
        setattr(doc, key, value)
    return doc


NS = {"cac": ubl.NS["cac"], "cbc": ubl.NS["cbc"], "ext": ubl.NS["ext"]}


def test_root_namespaces_and_version():
    root = etree.fromstring(ubl.build(build_doc()))
    assert etree.QName(root).localname == "Invoice"
    assert etree.QName(root).namespace == "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
    assert root.findtext("cbc:UBLVersionID", namespaces=NS) == "2.1"
    assert root.findtext("cbc:CustomizationID", namespaces=NS) == "urn:cen.eu:en16931:2017"
    assert root.findtext("cbc:ProfileID", namespaces=NS) == "reporting:1.0"


def test_invoice_type_code_name_encodes_subtype():
    standard = etree.fromstring(ubl.build(build_doc()))
    node = standard.find("cbc:InvoiceTypeCode", namespaces=NS)
    assert node.text == "388" and node.get("name") == "0100000"
    simplified = etree.fromstring(ubl.build(build_doc(subtype="simplified")))
    node = simplified.find("cbc:InvoiceTypeCode", namespaces=NS)
    assert node.get("name") == "0200000"


def test_element_order_follows_the_ubl_sequence():
    root = etree.fromstring(ubl.build(build_doc()))
    order = [etree.QName(child).localname for child in root]
    expected_prefix = ["UBLExtensions", "UBLVersionID", "CustomizationID", "ProfileID", "ID",
                       "UUID", "IssueDate", "IssueTime", "InvoiceTypeCode", "DocumentCurrencyCode",
                       "TaxCurrencyCode"]
    assert order[:len(expected_prefix)] == expected_prefix
    assert order.index("AdditionalDocumentReference") < order.index("AccountingSupplierParty")
    assert order.index("AccountingSupplierParty") < order.index("AccountingCustomerParty")
    assert order.index("TaxTotal") < order.index("LegalMonetaryTotal") < order.index("InvoiceLine")


def test_icv_qr_and_pih_references_are_present():
    root = etree.fromstring(ubl.build(build_doc()))
    refs = {r.findtext("cbc:ID", namespaces=NS): r for r in
            root.findall("cac:AdditionalDocumentReference", namespaces=NS)}
    assert set(refs) == {"ICV", "QR", "PIH"}
    assert refs["ICV"].findtext("cbc:UUID", namespaces=NS) == "7"
    assert refs["QR"].findtext("cac:Attachment/cbc:EmbeddedDocumentBinaryObject", namespaces=NS) == "BASE64QR"
    assert refs["PIH"].findtext("cac:Attachment/cbc:EmbeddedDocumentBinaryObject", namespaces=NS) == hashing.PIH_FIRST


def test_totals_arithmetic_satisfies_the_en16931_rules():
    root = etree.fromstring(ubl.build(build_doc()))
    line_ext = D(root.findtext("cac:LegalMonetaryTotal/cbc:LineExtensionAmount", namespaces=NS))
    tax_excl = D(root.findtext("cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount", namespaces=NS))
    tax_incl = D(root.findtext("cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount", namespaces=NS))
    payable = D(root.findtext("cac:LegalMonetaryTotal/cbc:PayableAmount", namespaces=NS))
    tax_amount = D(root.findtext("cac:TaxTotal/cbc:TaxAmount", namespaces=NS))
    allowance = D(root.findtext("cac:LegalMonetaryTotal/cbc:AllowanceTotalAmount", namespaces=NS) or "0")
    assert line_ext - allowance == tax_excl
    assert tax_excl + tax_amount == tax_incl
    assert payable == tax_incl


def test_supplier_party_carries_vat_crn_and_a_four_digit_building_number():
    root = etree.fromstring(ubl.build(build_doc()))
    party = "cac:AccountingSupplierParty/cac:Party/"
    assert root.findtext(party + "cac:PartyTaxScheme/cbc:CompanyID", namespaces=NS) == "310123456700003"
    assert root.findtext(party + "cac:PartyIdentification/cbc:ID", namespaces=NS) == "1010123456"
    building = root.findtext(party + "cac:PostalAddress/cbc:BuildingNumber", namespaces=NS)
    assert len(building) == 4 and building.isdigit()


def test_line_discount_lives_inside_price_as_the_spec_requires():
    root = etree.fromstring(ubl.build(build_doc()))
    lines = root.findall("cac:InvoiceLine", namespaces=NS)
    discount = lines[1].find("cac:Price/cac:AllowanceCharge", namespaces=NS)
    assert discount is not None
    assert discount.findtext("cbc:ChargeIndicator", namespaces=NS) == "false"
    assert D(discount.findtext("cbc:Amount", namespaces=NS)) == D("25.00")
    assert D(discount.findtext("cbc:BaseAmount", namespaces=NS)) == D("250.00")


def test_credit_note_uses_the_credit_note_root_and_references_the_original():
    doc = build_doc(doc_type="credit_note", billing_reference_id="INV-2026-0001",
                    billing_reference_uuid="11111111-1111-1111-1111-111111111111",
                    reason="مرتجع")
    root = etree.fromstring(ubl.build(doc))
    assert etree.QName(root).localname == "CreditNote"
    code = root.find("cbc:CreditNoteTypeCode", namespaces=NS)
    assert code.text == "381"
    ref = root.find("cac:BillingReference/cac:InvoiceDocumentReference", namespaces=NS)
    assert ref.findtext("cbc:ID", namespaces=NS) == "INV-2026-0001"
    assert ref.findtext("cbc:UUID", namespaces=NS).startswith("1111")
    assert root.findall("cac:CreditNoteLine", namespaces=NS)
    assert root.find("cac:CreditNoteLine/cbc:CreditedQuantity", namespaces=NS) is not None


def test_foreign_currency_adds_a_sar_tax_total():
    doc = build_doc(currency="USD", tax_currency="SAR", tax_amount_sar=D("281.25"))
    root = etree.fromstring(ubl.build(doc))
    totals = root.findall("cac:TaxTotal", namespaces=NS)
    assert len(totals) == 2
    assert totals[0].find("cbc:TaxAmount", namespaces=NS).get("currencyID") == "USD"
    assert totals[1].find("cbc:TaxAmount", namespaces=NS).get("currencyID") == "SAR"
    assert D(totals[1].findtext("cbc:TaxAmount", namespaces=NS)) == D("281.25")


def test_arabic_text_is_utf8_and_notes_carry_a_language_tag():
    doc = build_doc(note_ar="شكراً لتعاملكم", note_en="Thank you")
    root = etree.fromstring(ubl.build(doc))
    notes = root.findall("cbc:Note", namespaces=NS)
    assert [n.get("languageID") for n in notes] == ["ar", "en"]
    assert notes[0].text == "شكراً لتعاملكم"
