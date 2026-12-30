"""SQLAlchemy models.

Every business table carries ``tenant_id`` and inherits ``TenantMixin`` so the
tenancy guard in ``app.tenancy`` can filter or reject every query. Money and
rates are stored as canonical decimal strings (``DecimalString``) so SQLite and
Postgres both keep exact values instead of floats.
"""
from __future__ import annotations

import datetime as dt
import uuid as uuidlib
from decimal import Decimal

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Index,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from .db import Base
from .money import D, round2, round4


class DecimalString(TypeDecorator):
    """Stores a Decimal as a normalised string; reads back an exact Decimal."""

    impl = String(32)
    cache_ok = True

    def __init__(self, places: int = 2):
        super().__init__()
        self.places = places

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        d = D(value)
        d = round2(d) if self.places == 2 else round4(d)
        return f"{d:.{self.places}f}"

    def process_result_value(self, value, dialect):
        return None if value is None else D(value)


class TimestampMixin:
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=dt.datetime.utcnow, onupdate=dt.datetime.utcnow
    )


class TenantMixin:
    """Marker + column for every tenant-scoped table."""
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True, nullable=False)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class Tenant(Base, TimestampMixin):
    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name_ar: Mapped[str] = mapped_column(String(200), nullable=False)
    name_en: Mapped[str] = mapped_column(String(200), nullable=False)
    vat_number: Mapped[str] = mapped_column(String(15), nullable=False)
    crn: Mapped[str] = mapped_column(String(20), default="")
    street: Mapped[str] = mapped_column(String(200), default="")
    building: Mapped[str] = mapped_column(String(20), default="")
    district: Mapped[str] = mapped_column(String(100), default="")
    city: Mapped[str] = mapped_column(String(100), default="الرياض")
    postal_code: Mapped[str] = mapped_column(String(10), default="")
    country: Mapped[str] = mapped_column(String(2), default="SA")
    invoice_prefix: Mapped[str] = mapped_column(String(10), default="INV")
    default_currency: Mapped[str] = mapped_column(String(3), default="SAR")
    icv_counter: Mapped[int] = mapped_column(Integer, default=0)
    # ZATCA onboarding state (filled by the compliance flow; empty in the demo)
    csid_type: Mapped[str] = mapped_column(String(20), default="none")  # none|compliance|production
    csid_binary_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    csid_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    csid_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    csid_obtained_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    cert_serial: Mapped[str | None] = mapped_column(String(80), nullable=True)
    cert_subject: Mapped[str | None] = mapped_column(String(300), nullable=True)
    cert_fingerprint: Mapped[str | None] = mapped_column(String(120), nullable=True)
    cert_not_after: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    users: Mapped[list["User"]] = relationship(back_populates="tenant")


class User(Base, TenantMixin, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_user_tenant_email"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(200), nullable=False)
    name_ar: Mapped[str] = mapped_column(String(120), default="")
    name_en: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), default="owner")  # owner|accountant|viewer
    lang: Mapped[str] = mapped_column(String(2), default="ar")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    tenant: Mapped[Tenant] = relationship(back_populates="users")


class Customer(Base, TenantMixin, TimestampMixin):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name_ar: Mapped[str] = mapped_column(String(200), nullable=False)
    name_en: Mapped[str] = mapped_column(String(200), default="")
    vat_number: Mapped[str] = mapped_column(String(15), default="")
    crn: Mapped[str] = mapped_column(String(20), default="")
    street: Mapped[str] = mapped_column(String(200), default="")
    building: Mapped[str] = mapped_column(String(20), default="")
    district: Mapped[str] = mapped_column(String(100), default="")
    city: Mapped[str] = mapped_column(String(100), default="")
    postal_code: Mapped[str] = mapped_column(String(10), default="")
    country: Mapped[str] = mapped_column(String(2), default="SA")
    email: Mapped[str] = mapped_column(String(200), default="")
    phone: Mapped[str] = mapped_column(String(40), default="")
    is_company: Mapped[bool] = mapped_column(Boolean, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    @property
    def display_name(self) -> str:
        return self.name_ar or self.name_en


class DocumentSequence(Base, TenantMixin):
    __tablename__ = "document_sequences"
    __table_args__ = (
        UniqueConstraint("tenant_id", "doc_type", "year", name="uq_seq_tenant_type_year"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doc_type: Mapped[str] = mapped_column(String(20), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    next_value: Mapped[int] = mapped_column(Integer, default=1)


class Invoice(Base, TenantMixin, TimestampMixin):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("tenant_id", "number", name="uq_invoice_tenant_number"),
        UniqueConstraint("tenant_id", "icv", name="uq_invoice_tenant_icv"),
        UniqueConstraint("uuid", name="uq_invoice_uuid"),
        Index("ix_invoice_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), default=lambda: str(uuidlib.uuid4()))
    doc_type: Mapped[str] = mapped_column(String(20), default="invoice")  # invoice|credit_note|debit_note
    subtype: Mapped[str] = mapped_column(String(20), default="standard")  # standard|simplified
    number: Mapped[str] = mapped_column(String(40), nullable=False)
    icv: Mapped[int] = mapped_column(Integer, nullable=False)
    issue_date: Mapped[dt.date] = mapped_column(nullable=False)
    issue_time: Mapped[str] = mapped_column(String(8), default="00:00:00")
    issued_at_utc: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    due_date: Mapped[dt.date | None] = mapped_column(nullable=True)
    supply_date: Mapped[dt.date | None] = mapped_column(nullable=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), nullable=True)
    # Snapshots so a later customer edit never rewrites an issued tax document.
    customer_name_ar: Mapped[str] = mapped_column(String(200), default="")
    customer_name_en: Mapped[str] = mapped_column(String(200), default="")
    customer_vat: Mapped[str] = mapped_column(String(15), default="")
    customer_address: Mapped[str] = mapped_column(String(400), default="")

    currency: Mapped[str] = mapped_column(String(3), default="SAR")
    tax_currency: Mapped[str] = mapped_column(String(3), default="SAR")
    fx_rate: Mapped[Decimal] = mapped_column(DecimalString(4), default=Decimal("1"))
    fx_rate_source: Mapped[str] = mapped_column(String(80), default="fixed")
    fx_captured_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    payment_means_code: Mapped[str] = mapped_column(String(4), default="30")
    prices_include_vat: Mapped[bool] = mapped_column(Boolean, default=False)
    document_discount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    prepaid_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    note_ar: Mapped[str] = mapped_column(String(1000), default="")
    note_en: Mapped[str] = mapped_column(String(1000), default="")

    # totals
    line_extension_total: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    allowance_total: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    tax_exclusive_total: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    tax_amount_total: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    tax_inclusive_total: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    payable_rounding: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    payable_total: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    tax_amount_sar: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    tax_inclusive_sar: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))

    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft|issued|cleared|reported|rejected|cancelled
    hash: Mapped[str | None] = mapped_column(String(120), nullable=True)
    previous_hash: Mapped[str | None] = mapped_column(String(120), nullable=True)
    qr_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    xml_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    signed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    cert_fingerprint: Mapped[str | None] = mapped_column(String(120), nullable=True)
    signature_verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    submission_state: Mapped[str] = mapped_column(String(20), default="none")  # none|pending|submitting|done|failed
    submitted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    platform_status: Mapped[str] = mapped_column(String(40), default="")
    platform_response: Mapped[str | None] = mapped_column(Text, nullable=True)

    # notes
    original_invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"), nullable=True)
    original_invoice_number: Mapped[str] = mapped_column(String(40), default="")
    original_invoice_uuid: Mapped[str] = mapped_column(String(36), default="")
    reason: Mapped[str] = mapped_column(String(500), default="")

    lines: Mapped[list["InvoiceLine"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceLine.line_no"
    )
    tax_subtotals: Mapped[list["InvoiceTaxSubtotal"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan"
    )

    @property
    def is_note(self) -> bool:
        return self.doc_type in ("credit_note", "debit_note")

    @property
    def type_label_key(self) -> str:
        return {"invoice": "invoice", "credit_note": "credit_note", "debit_note": "debit_note"}[self.doc_type]


class InvoiceLine(Base, TenantMixin):
    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    line_no: Mapped[int] = mapped_column(Integer, default=1)
    item_code: Mapped[str] = mapped_column(String(40), default="")
    description_ar: Mapped[str] = mapped_column(String(400), default="")
    description_en: Mapped[str] = mapped_column(String(400), default="")
    quantity: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("1"))
    unit_code: Mapped[str] = mapped_column(String(8), default="PCE")
    unit_price: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    discount_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    discount_reason: Mapped[str] = mapped_column(String(200), default="")
    tax_rate: Mapped[Decimal] = mapped_column(DecimalString(4), default=Decimal("0.15"))
    tax_category: Mapped[str] = mapped_column(String(4), default="S")  # S|Z|E|O
    net_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    vat_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    gross_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))

    invoice: Mapped[Invoice] = relationship(back_populates="lines")


class InvoiceTaxSubtotal(Base, TenantMixin):
    __tablename__ = "invoice_tax_subtotals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    tax_category: Mapped[str] = mapped_column(String(4), default="S")
    tax_rate: Mapped[Decimal] = mapped_column(DecimalString(4), default=Decimal("0.15"))
    taxable_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))
    tax_amount: Mapped[Decimal] = mapped_column(DecimalString(2), default=Decimal("0"))

    invoice: Mapped[Invoice] = relationship(back_populates="tax_subtotals")


class SubmissionAttempt(Base, TenantMixin):
    __tablename__ = "submission_attempts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "invoice_id", "attempt_no", name="uq_attempt_no"),
        Index("ix_attempt_idem", "tenant_id", "idempotency_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(200), default="")
    request_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outcome: Mapped[str] = mapped_column(String(20), default="retry")  # success|retry|rejected|error|replayed
    error: Mapped[str] = mapped_column(String(500), default="")
    response_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class FxRate(Base, TenantMixin):
    __tablename__ = "fx_rates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base: Mapped[str] = mapped_column(String(3), default="USD")
    quote: Mapped[str] = mapped_column(String(3), default="SAR")
    rate: Mapped[Decimal] = mapped_column(DecimalString(4), default=Decimal("3.75"))
    source: Mapped[str] = mapped_column(String(80), default="seed")
    captured_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"), nullable=True)


class AuditLog(Base, TenantMixin):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    actor: Mapped[str] = mapped_column(String(200), default="system")
    actor_role: Mapped[str] = mapped_column(String(20), default="system")
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(40), default="")
    entity_id: Mapped[str] = mapped_column(String(40), default="")
    summary: Mapped[str] = mapped_column(String(400), default="")
    before_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(300), default="")
    request_id: Mapped[str] = mapped_column(String(40), default="")
