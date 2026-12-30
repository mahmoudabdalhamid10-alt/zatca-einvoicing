"""Test harness: an isolated SQLite database and data dir per run."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="zatca-tests-"))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TMP / 'test.db'}")
os.environ.setdefault("DATA_DIR", str(TMP))
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("ZATCA_MODE", "simulator")
os.environ.setdefault("SUBMIT_BASE_DELAY", "0")
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.db import Base, SessionLocal, engine  # noqa: E402
from app.models import Customer, Tenant, User  # noqa: E402
from app.security import hash_password  # noqa: E402
from app.services import invoicing, zatca_client  # noqa: E402
from app.tenancy import system_scope, tenant_scope  # noqa: E402


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def tenants(db):
    with system_scope():
        a = Tenant(slug="alpha", name_ar="شركة ألفا", name_en="Alpha Co.",
                   vat_number="310123456700003", crn="1010000001", street="طريق الملك فهد",
                   building="7453", district="العليا", city="الرياض", postal_code="12244")
        b = Tenant(slug="beta", name_ar="شركة بيتا", name_en="Beta Co.",
                   vat_number="312345678900003", crn="1010000002", street="شارع التحلية",
                   building="3312", district="الروضة", city="جدة", postal_code="23434")
        db.add_all([a, b])
        db.flush()
        ua = User(tenant_id=a.id, email="a@alpha.sa", name_ar="أ", password_hash=hash_password("pw"), role="owner")
        ub = User(tenant_id=b.id, email="b@beta.sa", name_ar="ب", password_hash=hash_password("pw"), role="owner")
        db.add_all([ua, ub])
        db.flush()
        ca = Customer(tenant_id=a.id, name_ar="عميل ألفا", name_en="Alpha Customer",
                      vat_number="311111111100003", crn="1011111111", street="شارع ١",
                      building="1111", district="حي", city="الرياض", postal_code="11111")
        cb = Customer(tenant_id=b.id, name_ar="عميل بيتا", name_en="Beta Customer",
                      vat_number="312222222200003", crn="1022222222", street="شارع ٢",
                      building="2222", district="حي", city="جدة", postal_code="22222")
        db.add_all([ca, cb])
        db.commit()
        ids = {"a": a.id, "b": b.id, "ua": ua.id, "ub": ub.id, "ca": ca.id, "cb": cb.id}
    return ids


def make_invoice(db, tenant_id, customer_id, *, subtype="standard", currency="SAR",
                 lines=None, discount="0", user_id=None, prices_include_vat=False):
    with system_scope():
        tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id)).scalar_one()
        user = db.execute(select(User).where(User.id == user_id)).scalar_one() if user_id else None
    with tenant_scope(tenant_id, {"email": "test@x", "role": "owner"}):
        payload = invoicing.DraftPayload(
            subtype=subtype, customer_id=customer_id, currency=currency,
            document_discount=__import__("decimal").Decimal(discount),
            prices_include_vat=prices_include_vat,
            lines=[invoicing.DraftLine(**line) for line in (lines or [
                {"description_ar": "بند", "description_en": "Item",
                 "quantity": __import__("decimal").Decimal("2"),
                 "unit_price": __import__("decimal").Decimal("1000")},
            ])],
        )
        invoice = invoicing.create_draft(db, tenant, user, payload)
        db.commit()
        return invoice


def issue(db, invoice):
    with system_scope():
        tenant = db.execute(select(Tenant).where(Tenant.id == invoice.tenant_id)).scalar_one()
    with tenant_scope(invoice.tenant_id, {"email": "test@x", "role": "owner"}):
        invoicing.issue_invoice(db, invoice, tenant)
        db.commit()
    return invoice


def submit(db, invoice, client=None, **kwargs):
    with system_scope():
        tenant = db.execute(select(Tenant).where(Tenant.id == invoice.tenant_id)).scalar_one()
    with tenant_scope(invoice.tenant_id, {"email": "test@x", "role": "owner"}):
        result = invoicing.submit_invoice(db, invoice, tenant, client or zatca_client.SimulatorClient(), **kwargs)
        db.commit()
    return result
