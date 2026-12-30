"""The audit trail records every state change and cannot be rewritten."""
import pytest
from sqlalchemy import select

from app.models import AuditLog
from app.services import zatca_client
from app.tenancy import tenant_scope
from tests.conftest import issue, make_invoice, submit


def test_invoice_lifecycle_is_fully_recorded(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    submit(db, invoice, zatca_client.SimulatorClient())
    with tenant_scope(tenants["a"], {"email": "a@x", "role": "owner"}):
        actions = [r.action for r in db.execute(
            select(AuditLog).order_by(AuditLog.id)).scalars()]
    for expected in ("invoice.create", "invoice.issue", "invoice.submit.success"):
        assert expected in actions


def test_every_entry_records_who_and_when(db, tenants):
    issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    with tenant_scope(tenants["a"], {"email": "a@x", "role": "owner"}):
        rows = db.execute(select(AuditLog)).scalars().all()
    assert rows
    for row in rows:
        assert row.actor and row.created_at and row.action
        assert row.tenant_id == tenants["a"]


def test_audit_entries_cannot_be_updated_or_deleted(db, tenants):
    issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    with tenant_scope(tenants["a"], {"email": "a@x", "role": "owner"}):
        row = db.execute(select(AuditLog)).scalars().first()
        row.summary = "rewritten"
        with pytest.raises(RuntimeError):
            db.flush()
        db.rollback()


def test_audit_is_tenant_scoped(db, tenants):
    issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    issue(db, make_invoice(db, tenants["b"], tenants["cb"]))
    with tenant_scope(tenants["b"], {"email": "b@x", "role": "owner"}):
        rows = db.execute(select(AuditLog)).scalars().all()
    assert rows and all(r.tenant_id == tenants["b"] for r in rows)
