"""Tenant isolation is enforced in the data layer, not only in routes."""
import pytest
from sqlalchemy import select

from app.models import Invoice
from app.tenancy import CrossTenantWrite, TenantContextMissing, tenant_scope
from tests.conftest import issue, make_invoice


def test_a_tenant_cannot_read_another_tenants_invoice_by_id(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    with tenant_scope(tenants["b"], {"email": "b@beta.sa", "role": "owner"}):
        found = db.execute(select(Invoice).where(Invoice.id == invoice.id)).scalar_one_or_none()
        assert found is None
        assert db.execute(select(Invoice)).scalars().all() == []


def test_each_tenant_only_sees_its_own_rows(db, tenants):
    issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    issue(db, make_invoice(db, tenants["b"], tenants["cb"]))
    with tenant_scope(tenants["a"], {"email": "a@x", "role": "owner"}):
        rows_a = db.execute(select(Invoice)).scalars().all()
    with tenant_scope(tenants["b"], {"email": "b@x", "role": "owner"}):
        rows_b = db.execute(select(Invoice)).scalars().all()
    assert len(rows_a) == 1 and len(rows_b) == 1
    assert rows_a[0].id != rows_b[0].id


def test_queries_without_a_tenant_are_refused(db, tenants):
    with pytest.raises(TenantContextMissing):
        db.execute(select(Invoice)).scalars().all()


def test_a_write_cannot_target_another_tenant(db, tenants):
    from app.models import Customer

    with tenant_scope(tenants["b"], {"email": "b@x", "role": "owner"}):
        db.add(Customer(tenant_id=tenants["a"], name_ar="تسلل"))
        with pytest.raises(CrossTenantWrite):
            db.flush()
        db.rollback()


def test_numbering_and_icv_are_per_tenant(db, tenants):
    a1 = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    a2 = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    b1 = issue(db, make_invoice(db, tenants["b"], tenants["cb"]))
    assert a1.number.endswith("0001") and a2.number.endswith("0002")
    assert b1.number.endswith("0001")
    assert (a1.icv, a2.icv, b1.icv) == (1, 2, 1)
