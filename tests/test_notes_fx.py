"""Credit notes, their linkage, and the FX snapshot."""
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from lxml import etree

from app.models import Invoice, Tenant
from app.services import invoicing, zatca_client
from app.tenancy import system_scope, tenant_scope
from tests.conftest import issue, make_invoice, submit


def test_credit_note_references_the_original_invoice(db, tenants):
    original = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    submit(db, original, zatca_client.SimulatorClient())
    with system_scope():
        tenant = db.execute(select(Tenant).where(Tenant.id == tenants["a"])).scalar_one()
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        note = invoicing.create_credit_note(db, tenant, None, original, reason="مرتجع")
        invoicing.issue_invoice(db, note, tenant)
        db.commit()
    assert note.doc_type == "credit_note"
    assert note.original_invoice_id == original.id
    assert note.original_invoice_uuid == original.uuid
    assert note.number.startswith("CN-")
    root = etree.fromstring(note.xml_body.encode())
    ns = {"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
          "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"}
    ref = root.find("cac:BillingReference/cac:InvoiceDocumentReference", namespaces=ns)
    assert ref.findtext("cbc:ID", namespaces=ns) == original.number
    assert ref.findtext("cbc:UUID", namespaces=ns) == original.uuid


def test_credit_note_cannot_exceed_the_original_amount(db, tenants):
    original = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    with system_scope():
        tenant = db.execute(select(Tenant).where(Tenant.id == tenants["a"])).scalar_one()
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        with pytest.raises(invoicing.InvoicingError):
            invoicing.create_credit_note(
                db, tenant, None, original, reason="too much",
                lines=[invoicing.DraftLine(description_ar="x", quantity=D("10"),
                                           unit_price=D("1000.00"))],
            )


def test_partial_credit_notes_accumulate_against_the_original(db, tenants):
    original = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    with system_scope():
        tenant = db.execute(select(Tenant).where(Tenant.id == tenants["a"])).scalar_one()
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        note = invoicing.create_credit_note(
            db, tenant, None, original, reason="جزئي",
            lines=[invoicing.DraftLine(description_ar="x", quantity=D("1"), unit_price=D("1000.00"))],
        )
        invoicing.issue_invoice(db, note, tenant)
        db.commit()
    assert D(note.payable_total) < D(original.payable_total)


def test_fx_rate_is_captured_at_issue_and_never_recomputed(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"], currency="USD",
                                     lines=[{"description_ar": "x", "quantity": D("1"),
                                             "unit_price": D("1000.00")}]))
    stored_rate = invoice.fx_rate
    stored_sar = invoice.tax_amount_sar
    stored_captured = invoice.fx_captured_at
    assert stored_rate == D("3.7500")
    assert stored_sar == D("562.50")

    # A later rate change must not move an invoice that is already issued.
    from app.models import FxRate
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        db.add(FxRate(tenant_id=tenants["a"], base="USD", quote="SAR", rate=D("3.80"), source="changed"))
        db.commit()
        again = db.execute(select(Invoice).where(Invoice.id == invoice.id)).scalar_one()
    assert again.fx_rate == stored_rate
    assert again.tax_amount_sar == stored_sar
    assert again.fx_captured_at == stored_captured
    assert again.fx_rate_source == "fixed"


def test_sar_invoice_has_identity_rate(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    assert invoice.fx_rate == D("1.0000")
    assert invoice.tax_amount_sar == invoice.tax_amount_total
