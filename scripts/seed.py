"""Seed believable Saudi sample data.

Two tenants so tenant isolation can be demonstrated, five customers, a handful
of invoices across standard/simplified/foreign-currency/discount cases, one
credit note and one draft. Every invoice goes through the real lifecycle
(create -> issue -> submit), so the hashes, QR codes, signatures and audit rows
are genuine rather than hand-written fixtures.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from decimal import Decimal as D
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

from app.db import Base, SessionLocal, engine
from app.models import Customer, Invoice, Tenant, User
from app.security import hash_password
from app.services import invoicing, zatca_client
from app.tenancy import system_scope, tenant_scope


def reset_database() -> None:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


def make_tenant(session, **kwargs) -> Tenant:
    tenant = Tenant(**kwargs)
    session.add(tenant)
    session.flush()
    return tenant


def make_user(session, tenant: Tenant, email: str, name_ar: str, name_en: str, role="owner") -> User:
    user = User(
        tenant_id=tenant.id, email=email, name_ar=name_ar, name_en=name_en,
        password_hash=hash_password("Zatca@2026"), role=role, lang="ar",
    )
    session.add(user)
    session.flush()
    return user


def seed() -> None:
    reset_database()
    session = SessionLocal()
    try:
        with system_scope():
            nada = make_tenant(
                session, slug="alnada", name_ar="شركة الندى للتجارة",
                name_en="Al Nada Trading Co.", vat_number="310123456700003",
                crn="1010123456", street="طريق الملك فهد", building="7453",
                district="العليا", city="الرياض", postal_code="12244",
                invoice_prefix="INV", default_currency="SAR",
            )
            waha = make_tenant(
                session, slug="alwaha", name_ar="مؤسسة الواحة التجارية",
                name_en="Al Waha Commercial Est.", vat_number="312345678900003",
                crn="1010555666", street="شارع التحلية", building="3312",
                district="الروضة", city="جدة", postal_code="23434",
                invoice_prefix="WAH",
            )
            nada_user = make_user(session, nada, "owner@alnada.sa", "محمود الندى", "Mahmoud Al Nada")
            waha_user = make_user(session, waha, "owner@alwaha.sa", "سارة الواحة", "Sara Al Waha")
            session.commit()

        # ---------------- tenant 1: the demo company ----------------
        with tenant_scope(nada.id, {"email": nada_user.email, "role": "owner"}):
            customers = [
                Customer(tenant_id=nada.id, name_ar="شركة البناء الحديث", name_en="Modern Build Co.",
                         vat_number="311234567800003", crn="1010777888", street="شارع الأمير سلطان",
                         building="2211", district="الملز", city="الرياض", postal_code="11432",
                         email="ap@modernbuild.sa", phone="+966501112233"),
                Customer(tenant_id=nada.id, name_ar="مؤسسة النخيل للتجزئة", name_en="Al Nakheel Retail",
                         vat_number="313456789000003", crn="4030111222", street="طريق المدينة",
                         building="5621", district="الروضة", city="جدة", postal_code="23434",
                         email="finance@nakheel.sa", phone="+966552223344"),
                Customer(tenant_id=nada.id, name_ar="شركة تقنية المستقبل", name_en="Future Tech Solutions",
                         vat_number="314567890100003", crn="2050333444", street="شارع الملك سعود",
                         building="1188", district="العليا", city="الدمام", postal_code="32241",
                         email="billing@futuretech.sa", phone="+966533334455"),
                Customer(tenant_id=nada.id, name_ar="مؤسسة البحر الأحمر", name_en="Red Sea Trading Est.",
                         vat_number="315678901200003", crn="4030555666", street="الكورنيش الشمالي",
                         building="9001", district="الشاطئ", city="جدة", postal_code="23511"),
                Customer(tenant_id=nada.id, name_ar="عميل نقدي", name_en="Cash customer",
                         is_company=False, city="الرياض"),
            ]
            session.add_all(customers)
            session.flush()

            def draft(subtype, customer, lines, **kw):
                payload = invoicing.DraftPayload(
                    subtype=subtype, customer_id=customer.id,
                    currency=kw.pop("currency", "SAR"),
                    prices_include_vat=kw.pop("prices_include_vat", False),
                    document_discount=D(kw.pop("document_discount", "0")),
                    note_ar=kw.pop("note_ar", ""),
                    note_en=kw.pop("note_en", ""),
                    lines=[invoicing.DraftLine(**line) for line in lines],
                    **kw,
                )
                invoice = invoicing.create_draft(session, nada, nada_user, payload)
                invoicing.issue_invoice(session, invoice, nada)
                return invoice

            inv1 = draft(
                "standard", customers[0],
                [
                    {"description_ar": "توريد حديد تسليح 12 مم", "description_en": "Steel rebar 12mm",
                     "quantity": D("40"), "unit_price": D("1850.00"), "unit_code": "TNE"},
                    {"description_ar": "أعمال تركيب", "description_en": "Installation works",
                     "quantity": D("1"), "unit_price": D("12500.00")},
                ],
                note_ar="توريد للمشروع رقم ٤٤١", note_en="Supply for project 441",
            )
            invoicing.submit_invoice(session, inv1, nada, zatca_client.SimulatorClient())

            inv2 = draft(
                "simplified", customers[4],
                [
                    {"description_ar": "خدمات صيانة مكيفات", "description_en": "AC maintenance",
                     "quantity": D("2"), "unit_price": D("450.00")},
                    {"description_ar": "قطع غيار", "description_en": "Spare parts",
                     "quantity": D("3"), "unit_price": D("210.00"), "discount": D("30.00")},
                ],
                note_ar="شكراً لتعاملكم معنا",
            )
            invoicing.submit_invoice(session, inv2, nada, zatca_client.SimulatorClient())

            inv3 = draft(
                "standard", customers[1],
                [
                    {"description_ar": "استشارات تقنية (٤٠ ساعة)", "description_en": "Technical consulting (40h)",
                     "quantity": D("40"), "unit_price": D("95.00")},
                    {"description_ar": "تدريب فريق", "description_en": "Team training",
                     "quantity": D("2"), "unit_price": D("1200.00")},
                ],
                currency="USD",
                note_en="Consulting engagement, billed in USD",
            )
            invoicing.submit_invoice(session, inv3, nada, zatca_client.SimulatorClient())

            inv4 = draft(
                "standard", customers[2],
                [
                    {"description_ar": "أجهزة شبكات", "description_en": "Network equipment",
                     "quantity": D("6"), "unit_price": D("2350.00")},
                    {"description_ar": "تركيب وتشغيل", "description_en": "Installation and commissioning",
                     "quantity": D("1"), "unit_price": D("4800.00")},
                    {"description_ar": "ضمان ممتد سنة", "description_en": "One-year extended warranty",
                     "quantity": D("1"), "unit_price": D("990.00")},
                ],
                document_discount=D("1500.00"),
                note_ar="خصم تعاقدي على إجمالي الفاتورة",
            )
            invoicing.submit_invoice(session, inv4, nada, zatca_client.SimulatorClient())

            # a credit note against the first invoice (partial return)
            note = invoicing.create_credit_note(
                session, nada, nada_user, inv1, reason="مرتجع ٥ أطنان حديد / Return of 5 tonnes",
                lines=[invoicing.DraftLine(
                    description_ar="مرتجع حديد تسليح 12 مم", description_en="Returned steel rebar 12mm",
                    quantity=D("5"), unit_price=D("1850.00"), unit_code="TNE",
                )],
            )
            invoicing.issue_invoice(session, note, nada)
            invoicing.submit_invoice(session, note, nada, zatca_client.SimulatorClient())

            # one draft left for the walkthrough
            draft(
                "standard", customers[3],
                [{"description_ar": "خدمات لوجستية", "description_en": "Logistics services",
                  "quantity": D("1"), "unit_price": D("7800.00")}],
                note_ar="مسودة للمراجعة",
            )
            session.commit()

        # ---------------- tenant 2: isolation proof ----------------
        with tenant_scope(waha.id, {"email": waha_user.email, "role": "owner"}):
            waha_customer = Customer(
                tenant_id=waha.id, name_ar="مؤسسة الرياض للتوزيع", name_en="Riyadh Distribution Est.",
                vat_number="316789012300003", crn="1010999888", street="طريق مكة",
                building="4455", district="السويدي", city="الرياض", postal_code="12781",
            )
            session.add(waha_customer)
            session.flush()
            payload = invoicing.DraftPayload(
                subtype="standard", customer_id=waha_customer.id,
                lines=[invoicing.DraftLine(description_ar="توريد مواد غذائية",
                                           description_en="Food supplies",
                                           quantity=D("120"), unit_price=D("42.50"))],
            )
            other = invoicing.create_draft(session, waha, waha_user, payload)
            invoicing.issue_invoice(session, other, waha)
            invoicing.submit_invoice(session, other, waha, zatca_client.SimulatorClient())
            session.commit()

        with system_scope():
            total = len(session.execute(select(Invoice)).scalars().all())
        print("Seeded tenants:", nada.slug, waha.slug)
        print("Invoices:", total)
    finally:
        session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="drop and recreate all tables")
    args = parser.parse_args()
    if args.reset:
        reset_database()
    seed()
