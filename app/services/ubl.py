"""UBL 2.1 invoice generation in the structure ZATCA requires.

Element order follows the UBL 2.1 sequence (the schema is sequence-ordered) and
the mandatory/optional cardinalities of the ZATCA XML Implementation Standard
v1.2. The signature block is inserted later by ``app.services.signing``; this
module only produces the document with an empty <ext:UBLExtensions/> shell.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from lxml import etree

from ..money import D, ZERO, round2

NS = {
    None: "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "ext": "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2",
}
CREDIT_NOTE_NS = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"

PROFILE_ID = "reporting:1.0"           # BR-KSA-EN16931-01
CUSTOMIZATION_ID = "urn:cen.eu:en16931:2017"
UBL_VERSION = "2.1"


def qn(tag: str) -> str:
    if ":" not in tag:
        return tag
    prefix, local = tag.split(":", 1)
    return f"{{{NS[prefix]}}}{local}"


def sub(parent, tag: str, text: str | None = None, **attrib):
    node = etree.SubElement(parent, qn(tag))
    for key, value in attrib.items():
        if value is not None:
            node.set(key, str(value))
    if text is not None:
        node.text = str(text)
    return node


@dataclass
class Party:
    name_ar: str = ""
    name_en: str = ""
    vat_number: str = ""
    crn: str = ""
    street: str = ""
    building: str = ""
    district: str = ""
    city: str = ""
    postal_code: str = ""
    country: str = "SA"

    @property
    def registration_name(self) -> str:
        return self.name_ar or self.name_en


@dataclass
class UblLine:
    id: int
    name: str
    quantity: Decimal
    unit_code: str
    line_extension: Decimal
    vat_amount: Decimal
    tax_category: str
    tax_rate: Decimal
    unit_price: Decimal
    discount: Decimal = ZERO
    discount_reason: str = ""


@dataclass
class UblTaxSubtotal:
    tax_category: str
    tax_rate: Decimal
    taxable_amount: Decimal
    tax_amount: Decimal
    exemption_reason: str = ""


@dataclass
class UblDocument:
    doc_type: str = "invoice"
    subtype: str = "standard"
    number: str = ""
    uuid: str = ""
    icv: int = 1
    issue_date: dt.date = dt.date.today()
    issue_time: str = "00:00:00"
    currency: str = "SAR"
    tax_currency: str = "SAR"
    fx_rate: Decimal = D("1")
    seller: Party = field(default_factory=Party)
    buyer: Party = field(default_factory=Party)
    lines: list[UblLine] = field(default_factory=list)
    tax_subtotals: list[UblTaxSubtotal] = field(default_factory=list)
    line_extension_total: Decimal = ZERO
    allowance_total: Decimal = ZERO
    tax_exclusive_total: Decimal = ZERO
    tax_amount_total: Decimal = ZERO
    tax_inclusive_total: Decimal = ZERO
    prepaid_amount: Decimal = ZERO
    payable_rounding: Decimal = ZERO
    payable_total: Decimal = ZERO
    tax_amount_sar: Decimal = ZERO
    payment_means_code: str = "30"
    note_ar: str = ""
    note_en: str = ""
    supply_date: dt.date | None = None
    previous_hash: str = ""
    qr_payload: str = ""
    billing_reference_id: str = ""
    billing_reference_uuid: str = ""
    billing_reference_date: dt.date | None = None
    reason: str = ""

    @property
    def is_credit_note(self) -> bool:
        return self.doc_type == "credit_note"

    @property
    def type_code(self) -> str:
        return {"invoice": "388", "debit_note": "383", "credit_note": "381"}[self.doc_type]

    @property
    def type_name(self) -> str:
        """NNPNESB, per BR-KSA-06: subtype (01 standard / 02 simplified) + flags."""
        return "0100000" if self.subtype == "standard" else "0200000"


def _party(parent, tag: str, party: Party, *, include_address: bool = True) -> None:
    node = sub(parent, tag)
    p = sub(node, "cac:Party")
    if party.crn:
        ident = sub(p, "cac:PartyIdentification")
        sub(ident, "cbc:ID", party.crn, schemeID="CRN")
    if include_address:
        addr = sub(p, "cac:PostalAddress")
        sub(addr, "cbc:StreetName", party.street or "-")
        sub(addr, "cbc:BuildingNumber", party.building or "0000")
        sub(addr, "cbc:CitySubdivisionName", party.district or "-")
        sub(addr, "cbc:CityName", party.city or "-")
        sub(addr, "cbc:PostalZone", party.postal_code or "00000")
        sub(addr, "cbc:CountrySubentity", party.city or "-")
        country = sub(addr, "cac:Country")
        sub(country, "cbc:IdentificationCode", party.country or "SA")
    if party.vat_number:
        scheme = sub(p, "cac:PartyTaxScheme")
        sub(scheme, "cbc:CompanyID", party.vat_number)
        tax_scheme = sub(scheme, "cac:TaxScheme")
        sub(tax_scheme, "cbc:ID", "VAT")
    legal = sub(p, "cac:PartyLegalEntity")
    sub(legal, "cbc:RegistrationName", party.registration_name or "-")


def build(doc: UblDocument) -> bytes:
    nsmap = dict(NS)
    root_tag = "CreditNote" if doc.is_credit_note else "Invoice"
    if doc.is_credit_note:
        nsmap[None] = CREDIT_NOTE_NS
    root = etree.Element(f"{{{nsmap[None]}}}{root_tag}", nsmap=nsmap)

    # 1. Extension shell. signing.py fills this with the XAdES stamp.
    ext = sub(root, "ext:UBLExtensions")
    etree.SubElement(ext, qn("ext:UBLExtension"))

    sub(root, "cbc:UBLVersionID", UBL_VERSION)
    sub(root, "cbc:CustomizationID", CUSTOMIZATION_ID)
    sub(root, "cbc:ProfileID", PROFILE_ID)
    sub(root, "cbc:ID", doc.number)
    sub(root, "cbc:UUID", doc.uuid)
    sub(root, "cbc:IssueDate", doc.issue_date.isoformat())
    sub(root, "cbc:IssueTime", doc.issue_time)
    if doc.is_credit_note:
        sub(root, "cbc:CreditNoteTypeCode", doc.type_code, name=doc.type_name)
    else:
        sub(root, "cbc:InvoiceTypeCode", doc.type_code, name=doc.type_name)
    if doc.note_ar:
        sub(root, "cbc:Note", doc.note_ar, languageID="ar")
    if doc.note_en:
        sub(root, "cbc:Note", doc.note_en, languageID="en")
    sub(root, "cbc:DocumentCurrencyCode", doc.currency)
    sub(root, "cbc:TaxCurrencyCode", doc.tax_currency)

    if doc.billing_reference_id:
        ref = sub(root, "cac:BillingReference")
        inv_ref = sub(ref, "cac:InvoiceDocumentReference")
        sub(inv_ref, "cbc:ID", doc.billing_reference_id)
        if doc.billing_reference_uuid:
            sub(inv_ref, "cbc:UUID", doc.billing_reference_uuid)
        if doc.billing_reference_date:
            sub(inv_ref, "cbc:IssueDate", doc.billing_reference_date.isoformat())

    icv = sub(root, "cac:AdditionalDocumentReference")
    sub(icv, "cbc:ID", "ICV")
    sub(icv, "cbc:UUID", str(doc.icv))

    qr = sub(root, "cac:AdditionalDocumentReference")
    sub(qr, "cbc:ID", "QR")
    attach = sub(qr, "cac:Attachment")
    sub(
        attach,
        "cbc:EmbeddedDocumentBinaryObject",
        doc.qr_payload,
        mimeCode="text/plain",
        encodingCode="Base64",
    )

    pih = sub(root, "cac:AdditionalDocumentReference")
    sub(pih, "cbc:ID", "PIH")
    pih_attach = sub(pih, "cac:Attachment")
    sub(
        pih_attach,
        "cbc:EmbeddedDocumentBinaryObject",
        doc.previous_hash,
        mimeCode="text/plain",
    )

    _party(root, "cac:AccountingSupplierParty", doc.seller)
    _party(root, "cac:AccountingCustomerParty", doc.buyer)

    delivery_date = doc.supply_date or doc.issue_date
    delivery = sub(root, "cac:Delivery")
    sub(delivery, "cbc:ActualDeliveryDate", delivery_date.isoformat())

    means = sub(root, "cac:PaymentMeans")
    sub(means, "cbc:PaymentMeansCode", doc.payment_means_code)
    if doc.reason:
        sub(means, "cbc:InstructionNote", doc.reason)

    if doc.allowance_total and doc.allowance_total > 0:
        ac = sub(root, "cac:AllowanceCharge")
        sub(ac, "cbc:ChargeIndicator", "false")
        sub(ac, "cbc:AllowanceChargeReasonCode", "95")
        sub(ac, "cbc:AllowanceChargeReason", "Document level discount")
        sub(ac, "cbc:Amount", str(round2(doc.allowance_total)), currencyID=doc.currency)
        sub(ac, "cbc:BaseAmount", str(round2(doc.line_extension_total)), currencyID=doc.currency)
        cat = sub(ac, "cac:TaxCategory")
        sub(cat, "cbc:ID", "S")
        sub(cat, "cbc:Percent", f"{D('0.15') * 100:.2f}")
        scheme = sub(cat, "cac:TaxScheme")
        sub(scheme, "cbc:ID", "VAT")

    tax_total = sub(root, "cac:TaxTotal")
    sub(tax_total, "cbc:TaxAmount", str(round2(doc.tax_amount_total)), currencyID=doc.currency)
    for st in doc.tax_subtotals:
        st_node = sub(tax_total, "cac:TaxSubtotal")
        sub(st_node, "cbc:TaxableAmount", str(round2(st.taxable_amount)), currencyID=doc.currency)
        sub(st_node, "cbc:TaxAmount", str(round2(st.tax_amount)), currencyID=doc.currency)
        cat = sub(st_node, "cac:TaxCategory")
        sub(cat, "cbc:ID", st.tax_category)
        sub(cat, "cbc:Percent", f"{D(st.tax_rate) * 100:.2f}")
        if st.tax_category in ("E", "O") and st.exemption_reason:
            sub(cat, "cbc:TaxExemptionReasonCode", st.exemption_reason)
        scheme = sub(cat, "cac:TaxScheme")
        sub(scheme, "cbc:ID", "VAT")

    if doc.tax_currency and doc.tax_currency != doc.currency:
        sar_total = sub(root, "cac:TaxTotal")
        sub(sar_total, "cbc:TaxAmount", str(round2(doc.tax_amount_sar)), currencyID=doc.tax_currency)

    total = sub(root, "cac:LegalMonetaryTotal")
    sub(total, "cbc:LineExtensionAmount", str(round2(doc.line_extension_total)), currencyID=doc.currency)
    sub(total, "cbc:TaxExclusiveAmount", str(round2(doc.tax_exclusive_total)), currencyID=doc.currency)
    sub(total, "cbc:TaxInclusiveAmount", str(round2(doc.tax_inclusive_total)), currencyID=doc.currency)
    if doc.allowance_total and doc.allowance_total > 0:
        sub(total, "cbc:AllowanceTotalAmount", str(round2(doc.allowance_total)), currencyID=doc.currency)
    if doc.prepaid_amount and doc.prepaid_amount > 0:
        sub(total, "cbc:PrepaidAmount", str(round2(doc.prepaid_amount)), currencyID=doc.currency)
    sub(total, "cbc:PayableRoundingAmount", str(round2(doc.payable_rounding)), currencyID=doc.currency)
    sub(total, "cbc:PayableAmount", str(round2(doc.payable_total)), currencyID=doc.currency)

    line_tag = "cac:CreditNoteLine" if doc.is_credit_note else "cac:InvoiceLine"
    qty_tag = "cbc:CreditedQuantity" if doc.is_credit_note else "cbc:InvoicedQuantity"
    for line in doc.lines:
        node = sub(root, line_tag)
        sub(node, "cbc:ID", str(line.id))
        sub(node, qty_tag, f"{D(line.quantity):.2f}", unitCode=line.unit_code)
        sub(node, "cbc:LineExtensionAmount", str(round2(line.line_extension)), currencyID=doc.currency)
        line_tax = sub(node, "cac:TaxTotal")
        sub(line_tax, "cbc:TaxAmount", str(round2(line.vat_amount)), currencyID=doc.currency)
        sub(line_tax, "cbc:RoundingAmount",
            str(round2(line.line_extension + line.vat_amount)), currencyID=doc.currency)
        item = sub(node, "cac:Item")
        sub(item, "cbc:Name", line.name or "-")
        cat = sub(item, "cac:ClassifiedTaxCategory")
        sub(cat, "cbc:ID", line.tax_category)
        sub(cat, "cbc:Percent", f"{D(line.tax_rate) * 100:.2f}")
        scheme = sub(cat, "cac:TaxScheme")
        sub(scheme, "cbc:ID", "VAT")
        price = sub(node, "cac:Price")
        sub(price, "cbc:PriceAmount", str(round2(line.unit_price)), currencyID=doc.currency)
        sub(price, "cbc:BaseQuantity", f"{D(line.quantity):.2f}", unitCode=line.unit_code)
        if line.discount and line.discount > 0:
            disc = sub(price, "cac:AllowanceCharge")
            sub(disc, "cbc:ChargeIndicator", "false")
            sub(disc, "cbc:AllowanceChargeReasonCode", "95")
            if line.discount_reason:
                sub(disc, "cbc:AllowanceChargeReason", line.discount_reason)
            sub(disc, "cbc:Amount", str(round2(line.discount)), currencyID=doc.currency)
            sub(disc, "cbc:BaseAmount",
                str(round2(D(line.quantity) * D(line.unit_price))), currencyID=doc.currency)

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=False)
