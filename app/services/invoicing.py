"""Invoice lifecycle: draft -> issued (signed) -> submitted -> cleared/reported.

This is the only module that writes invoice state, so the audit trail and the
hash chain cannot be bypassed by a route handler.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
import time
import uuid as uuidlib
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    Customer, DocumentSequence, FxRate, Invoice, InvoiceLine, InvoiceTaxSubtotal,
    SubmissionAttempt, Tenant, User,
)
from ..money import D, ZERO, round2
from ..tenancy import current_actor
from . import audit, fx, hashing, qr, signing, tax, ubl, zatca_client

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        if key not in _locks:
            _locks[key] = threading.Lock()
        return _locks[key]


class InvoicingError(RuntimeError):
    pass


@dataclass
class DraftLine:
    description_ar: str = ""
    description_en: str = ""
    quantity: Decimal = D("1")
    unit_price: Decimal = ZERO
    discount: Decimal = ZERO
    discount_reason: str = ""
    tax_rate: Decimal = D("0.15")
    tax_category: str = "S"
    unit_code: str = "PCE"
    item_code: str = ""


@dataclass
class DraftPayload:
    subtype: str = "standard"
    customer_id: int | None = None
    currency: str = "SAR"
    prices_include_vat: bool = False
    document_discount: Decimal = ZERO
    prepaid_amount: Decimal = ZERO
    note_ar: str = ""
    note_en: str = ""
    payment_means_code: str = "30"
    issue_date: dt.date | None = None
    supply_date: dt.date | None = None
    lines: list[DraftLine] = field(default_factory=list)
    doc_type: str = "invoice"
    original_invoice_id: int | None = None
    reason: str = ""


def _next_sequence(session: Session, tenant: Tenant, doc_type: str, year: int) -> int:
    with _lock_for(f"seq:{tenant.id}:{doc_type}:{year}"):
        seq = session.execute(
            select(DocumentSequence).where(
                DocumentSequence.doc_type == doc_type, DocumentSequence.year == year
            )
        ).scalar_one_or_none()
        if seq is None:
            seq = DocumentSequence(tenant_id=tenant.id, doc_type=doc_type, year=year, next_value=1)
            session.add(seq)
        value = seq.next_value
        seq.next_value = value + 1
        session.flush()
        return value


def _next_icv(session: Session, tenant: Tenant) -> int:
    with _lock_for(f"icv:{tenant.id}"):
        # Re-read the counter inside the lock: the in-memory value can be stale
        # if another request allocated an ICV since this row was loaded.
        session.refresh(tenant, ["icv_counter"])
        tenant.icv_counter = (tenant.icv_counter or 0) + 1
        session.flush()
        return tenant.icv_counter


def _number(session: Session, tenant: Tenant, doc_type: str, year: int) -> str:
    if doc_type == "invoice":
        prefix = tenant.invoice_prefix or "INV"
    else:
        prefix = {"credit_note": "CN", "debit_note": "DN"}[doc_type]
    value = _next_sequence(session, tenant, doc_type, year)
    return f"{prefix}-{year}-{value:04d}"


def _snapshot_customer(invoice: Invoice, customer: Customer | None) -> None:
    if not customer:
        invoice.customer_name_ar = "عميل نقدي"
        invoice.customer_name_en = "Cash customer"
        invoice.customer_vat = ""
        invoice.customer_address = ""
        return
    invoice.customer_name_ar = customer.name_ar
    invoice.customer_name_en = customer.name_en
    invoice.customer_vat = customer.vat_number
    parts = [customer.building, customer.street, customer.district, customer.city, customer.postal_code]
    invoice.customer_address = "، ".join(p for p in parts if p)


def create_draft(
    session: Session,
    tenant: Tenant,
    user: User | None,
    payload: DraftPayload,
    *,
    ip: str = "",
    user_agent: str = "",
    request_id: str = "",
) -> Invoice:
    if not payload.lines:
        raise InvoicingError("أضف بنداً واحداً على الأقل / Add at least one line")
    now = dt.datetime.now(dt.timezone.utc)
    # The document date and time are local Saudi time; the QR timestamp and the
    # stored UTC value stay in UTC, as the specification requires.
    from zoneinfo import ZoneInfo

    local_now = now.astimezone(ZoneInfo(settings.timezone))
    issue_date = payload.issue_date or local_now.date()
    currency = (payload.currency or tenant.default_currency).upper()

    customer = None
    if payload.customer_id:
        customer = session.execute(
            select(Customer).where(Customer.id == payload.customer_id)
        ).scalar_one_or_none()
        if customer is None:
            raise InvoicingError("Customer not found")

    original = None
    if payload.doc_type in ("credit_note", "debit_note"):
        if not payload.original_invoice_id:
            raise InvoicingError("A credit or debit note needs the original invoice")
        original = session.execute(
            select(Invoice).where(Invoice.id == payload.original_invoice_id)
        ).scalar_one_or_none()
        if original is None:
            raise InvoicingError("Original invoice not found")
        if original.status == "draft":
            raise InvoicingError("The original invoice has not been issued yet")
        customer = session.execute(
            select(Customer).where(Customer.id == original.customer_id)
        ).scalar_one_or_none() if original.customer_id else customer

    invoice = Invoice(
        tenant_id=tenant.id,
        doc_type=payload.doc_type,
        subtype=payload.subtype,
        number=_number(session, tenant, payload.doc_type, issue_date.year),
        icv=_next_icv(session, tenant),
        issue_date=issue_date,
        issue_time=local_now.strftime("%H:%M:%S"),
        issued_at_utc=now.replace(tzinfo=None),
        supply_date=payload.supply_date or issue_date,
        customer_id=customer.id if customer else None,
        currency=currency,
        tax_currency="SAR",
        payment_means_code=payload.payment_means_code,
        prices_include_vat=payload.prices_include_vat,
        document_discount=round2(D(payload.document_discount)),
        prepaid_amount=round2(D(payload.prepaid_amount)),
        note_ar=payload.note_ar,
        note_en=payload.note_en,
        status="draft",
        reason=payload.reason,
    )
    if original is not None:
        invoice.original_invoice_id = original.id
        invoice.original_invoice_number = original.number
        invoice.original_invoice_uuid = original.uuid

    # Capture the rate once, at creation, and keep it on the invoice forever.
    if currency != "SAR":
        rate = fx.get_rate(session, tenant, currency)
        invoice.fx_rate = rate.rate
        invoice.fx_rate_source = rate.source
        invoice.fx_captured_at = rate.captured_at
        session.add(FxRate(
            tenant_id=tenant.id, base=currency, quote="SAR", rate=rate.rate,
            source=rate.source, captured_at=rate.captured_at, invoice_id=None,
        ))
    else:
        invoice.fx_rate = D("1")
        invoice.fx_rate_source = "identity"
        invoice.fx_captured_at = now.replace(tzinfo=None)

    _snapshot_customer(invoice, customer)

    inputs = [
        tax.LineInput(
            description_ar=line.description_ar or line.description_en,
            description_en=line.description_en,
            quantity=D(line.quantity),
            unit_price=D(line.unit_price),
            discount=D(line.discount),
            tax_rate=D(line.tax_rate),
            tax_category=line.tax_category,
            unit_code=line.unit_code,
            item_code=line.item_code,
            discount_reason=line.discount_reason,
        )
        for line in payload.lines
    ]
    totals = tax.calculate(
        inputs,
        document_discount=invoice.document_discount,
        prices_include_vat=invoice.prices_include_vat,
        prepaid=invoice.prepaid_amount,
        fx_rate=invoice.fx_rate,
    )
    _apply_totals(invoice, totals)
    session.add(invoice)
    session.flush()

    for computed in totals.lines:
        session.add(InvoiceLine(
            tenant_id=tenant.id,
            invoice_id=invoice.id,
            line_no=computed.line_no,
            item_code=computed.data.item_code,
            description_ar=computed.data.description_ar,
            description_en=computed.data.description_en,
            quantity=computed.data.quantity,
            unit_code=computed.data.unit_code,
            unit_price=computed.data.unit_price,
            discount_amount=computed.data.discount,
            discount_reason=computed.data.discount_reason,
            tax_rate=computed.data.tax_rate,
            tax_category=computed.data.tax_category,
            net_amount=computed.net,
            vat_amount=computed.vat,
            gross_amount=computed.gross,
        ))
    for st in totals.subtotals:
        session.add(InvoiceTaxSubtotal(
            tenant_id=tenant.id, invoice_id=invoice.id,
            tax_category=st.tax_category, tax_rate=st.tax_rate,
            taxable_amount=st.taxable_amount, tax_amount=st.tax_amount,
        ))
    session.flush()

    audit.record(
        session, action="invoice.create", entity_type="invoice", entity_id=invoice.id,
        summary=f"Draft {invoice.number} created",
        after={"number": invoice.number, "total": str(invoice.payable_total),
               "currency": invoice.currency, "subtype": invoice.subtype},
        ip=ip, user_agent=user_agent, request_id=request_id,
    )
    return invoice


def _apply_totals(invoice: Invoice, totals: tax.InvoiceTotals) -> None:
    invoice.line_extension_total = totals.line_extension_total
    invoice.allowance_total = totals.allowance_total
    invoice.tax_exclusive_total = totals.tax_exclusive_total
    invoice.tax_amount_total = totals.tax_amount_total
    invoice.tax_inclusive_total = totals.tax_inclusive_total
    invoice.payable_rounding = totals.payable_rounding
    invoice.payable_total = totals.payable_total
    invoice.tax_amount_sar = totals.tax_amount_sar
    invoice.tax_inclusive_sar = totals.tax_inclusive_sar


def _ubl_document(invoice: Invoice, tenant: Tenant, previous_hash: str) -> ubl.UblDocument:
    seller = ubl.Party(
        name_ar=tenant.name_ar, name_en=tenant.name_en, vat_number=tenant.vat_number,
        crn=tenant.crn, street=tenant.street, building=tenant.building,
        district=tenant.district, city=tenant.city, postal_code=tenant.postal_code,
        country=tenant.country,
    )
    buyer = ubl.Party(
        name_ar=invoice.customer_name_ar, name_en=invoice.customer_name_en,
        vat_number=invoice.customer_vat, street=invoice.customer_address,
        building="", district="", city="", postal_code="",
    )
    doc = ubl.UblDocument(
        doc_type=invoice.doc_type,
        subtype=invoice.subtype,
        number=invoice.number,
        uuid=invoice.uuid,
        icv=invoice.icv,
        issue_date=invoice.issue_date,
        issue_time=invoice.issue_time,
        currency=invoice.currency,
        tax_currency=invoice.tax_currency,
        fx_rate=invoice.fx_rate,
        seller=seller,
        buyer=buyer,
        line_extension_total=invoice.line_extension_total,
        allowance_total=invoice.allowance_total,
        tax_exclusive_total=invoice.tax_exclusive_total,
        tax_amount_total=invoice.tax_amount_total,
        tax_inclusive_total=invoice.tax_inclusive_total,
        prepaid_amount=invoice.prepaid_amount,
        payable_rounding=invoice.payable_rounding,
        payable_total=invoice.payable_total,
        tax_amount_sar=invoice.tax_amount_sar,
        payment_means_code=invoice.payment_means_code,
        note_ar=invoice.note_ar,
        note_en=invoice.note_en,
        supply_date=invoice.supply_date,
        previous_hash=previous_hash,
        qr_payload="",
        billing_reference_id=invoice.original_invoice_number,
        billing_reference_uuid=invoice.original_invoice_uuid,
        reason=invoice.reason,
    )
    doc.lines = [
        ubl.UblLine(
            id=line.line_no, name=line.description_ar or line.description_en,
            quantity=line.quantity, unit_code=line.unit_code,
            line_extension=line.net_amount, vat_amount=line.vat_amount,
            tax_category=line.tax_category, tax_rate=line.tax_rate,
            unit_price=line.unit_price, discount=line.discount_amount,
            discount_reason=line.discount_reason,
        )
        for line in invoice.lines
    ]
    doc.tax_subtotals = [
        ubl.UblTaxSubtotal(st.tax_category, st.tax_rate, st.taxable_amount, st.tax_amount)
        for st in invoice.tax_subtotals
    ]
    return doc


def previous_hash_for(session: Session, invoice: Invoice) -> str:
    if invoice.icv <= 1:
        return hashing.PIH_FIRST
    prior = session.execute(
        select(Invoice)
        .where(Invoice.icv == invoice.icv - 1, Invoice.hash.is_not(None))
        .order_by(Invoice.icv.desc())
        .limit(1)
    ).scalar_one_or_none()
    return prior.hash if prior and prior.hash else hashing.PIH_FIRST


def issue_invoice(
    session: Session,
    invoice: Invoice,
    tenant: Tenant,
    *,
    material: signing.KeyMaterial | None = None,
    ip: str = "",
    user_agent: str = "",
    request_id: str = "",
) -> Invoice:
    if invoice.status != "draft":
        raise InvoicingError("Only a draft can be issued")

    if material is None:
        material = signing.load_key_material(tenant.slug)
        if material is None:
            material = signing.generate_key_material(
                common_name=f"{tenant.slug}-EGS-01",
                organization=tenant.name_en or tenant.name_ar,
                organizational_unit="Riyadh Branch",
                vat_number=tenant.vat_number,
            )
            signing.save_key_material(material, tenant.slug)
        tenant.cert_serial = format(material.certificate.serial_number, "X")
        tenant.cert_subject = material.certificate.subject.rfc4514_string()
        tenant.cert_fingerprint = material.fingerprint
        tenant.cert_not_after = material.certificate.not_valid_after_utc.replace(tzinfo=None)

    previous = previous_hash_for(session, invoice)
    doc = _ubl_document(invoice, tenant, previous)
    unsigned_xml = ubl.build(doc)
    doc_hash = hashing.invoice_hash_from_xml(unsigned_xml)

    signed = signing.sign_document(
        unsigned_xml, material,
        signing_time=(invoice.issued_at_utc or dt.datetime.utcnow()).replace(tzinfo=dt.timezone.utc),
    )

    timestamp = (invoice.issued_at_utc or dt.datetime.utcnow()).replace(tzinfo=dt.timezone.utc)
    payload = qr.build_payload(
        seller_name=tenant.name_ar or tenant.name_en,
        vat_number=tenant.vat_number,
        timestamp=timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        total_with_vat=invoice.payable_total,
        vat_total=invoice.tax_amount_total,
        invoice_hash_b64=doc_hash,
        signature_b64=signing.sign_hash(doc_hash, material),
        public_key_b64=signed.public_key_b64,
        stamp_signature_b64=signed.stamp_signature_b64,
    )

    from lxml import etree

    root = etree.fromstring(signed.xml)
    qr_node = root.xpath(
        "//cac:AdditionalDocumentReference[cbc:ID='QR']/cac:Attachment/cbc:EmbeddedDocumentBinaryObject",
        namespaces=hashing.NS,
    )
    if qr_node:
        qr_node[0].text = payload
    final_xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=False)

    verification = signing.verify_document(final_xml)

    invoice.previous_hash = previous
    invoice.hash = doc_hash
    invoice.qr_payload = payload
    invoice.xml_body = final_xml.decode("utf-8")
    invoice.signed_at = dt.datetime.utcnow()
    invoice.cert_fingerprint = material.fingerprint
    invoice.signature_verified = bool(verification.get("signature_ok") and verification.get("document_digest_ok"))
    invoice.status = "issued"
    invoice.submission_state = "pending"
    session.flush()

    audit.record(
        session, action="invoice.issue", entity_type="invoice", entity_id=invoice.id,
        summary=f"{invoice.number} signed and stamped",
        after={"hash": invoice.hash, "icv": invoice.icv, "previous_hash": previous,
               "signature_verified": invoice.signature_verified},
        ip=ip, user_agent=user_agent, request_id=request_id,
    )
    return invoice


def submit_invoice(
    session: Session,
    invoice: Invoice,
    tenant: Tenant,
    client=None,
    *,
    max_attempts: int | None = None,
    base_delay: float | None = None,
    sleep=time.sleep,
    ip: str = "",
    request_id: str = "",
) -> dict:
    """Send the signed document, with retry/backoff and idempotency.

    A retry reuses the same UUID and hash, and the attempt rows carry one
    idempotency key derived from them, so the platform sees a single logical
    document no matter how many transport attempts it took.
    """
    if invoice.status == "draft" or not invoice.xml_body:
        raise InvoicingError("The invoice must be issued before it can be submitted")

    max_attempts = max_attempts or settings.max_attempts
    base_delay = settings.retry_base_delay if base_delay is None else base_delay

    stored_success = session.execute(
        select(SubmissionAttempt)
        .where(SubmissionAttempt.invoice_id == invoice.id, SubmissionAttempt.outcome == "success")
        .order_by(SubmissionAttempt.attempt_no)
        .limit(1)
    ).scalar_one_or_none()
    if stored_success is not None:
        audit.record(
            session, action="invoice.submit.replayed", entity_type="invoice", entity_id=invoice.id,
            summary=f"{invoice.number}: already accepted by the platform, nothing re-sent",
            ip=ip, request_id=request_id,
        )
        return {
            "replayed": True,
            "status": invoice.platform_status,
            "response": json.loads(invoice.platform_response or "{}"),
            "attempts": stored_success.attempt_no,
        }

    if client is None:
        client = zatca_client.build_client(tenant=tenant)
    kind = zatca_client.submission_kind(invoice)
    key = hashlib.sha256(
        f"{invoice.tenant_id}:{invoice.uuid}:{invoice.hash}".encode()
    ).hexdigest()
    xml_bytes = invoice.xml_body.encode("utf-8")

    invoice.submission_state = "submitting"
    session.flush()

    attempt_no = session.execute(
        select(func.count(SubmissionAttempt.id)).where(SubmissionAttempt.invoice_id == invoice.id)
    ).scalar_one()
    last: zatca_client.SubmissionResult | None = None
    delay = base_delay
    recorded: list[dict] = []

    for step in range(max_attempts):
        attempt_no += 1
        result = client.submit(
            xml_bytes=xml_bytes, invoice_hash=invoice.hash, uuid=invoice.uuid, kind=kind
        )
        last = result
        outcome = "success" if result.ok else ("rejected" if not result.retryable else "retry")
        session.add(SubmissionAttempt(
            tenant_id=invoice.tenant_id,
            invoice_id=invoice.id,
            attempt_no=attempt_no,
            idempotency_key=key,
            endpoint=result.endpoint,
            request_payload=json.dumps({
                "invoiceHash": invoice.hash, "uuid": invoice.uuid, "kind": kind,
            }),
            http_status=result.http_status,
            outcome=outcome,
            error=result.error[:500],
            response_body=json.dumps(result.response, ensure_ascii=False) if result.response else None,
            duration_ms=result.duration_ms,
        ))
        recorded.append({
            "attempt": attempt_no, "outcome": outcome,
            "http_status": result.http_status, "error": result.error,
            "duration_ms": result.duration_ms,
        })
        session.flush()
        audit.record(
            session, action=f"invoice.submit.{outcome}", entity_type="invoice", entity_id=invoice.id,
            summary=f"{invoice.number}: attempt {attempt_no} -> {outcome} ({result.http_status})",
            after={"attempt": attempt_no, "outcome": outcome, "status": result.http_status},
            ip=ip, request_id=request_id,
        )
        if result.ok or not result.retryable:
            break
        if step < max_attempts - 1:
            sleep(delay)
            delay = min(delay * 2, settings.retry_max_delay)

    assert last is not None
    invoice.submitted_at = dt.datetime.utcnow()
    invoice.platform_response = json.dumps(last.response, ensure_ascii=False) if last.response else None

    if last.ok:
        invoice.status = "cleared" if kind == "clearance" else "reported"
        invoice.platform_status = (
            (last.response or {}).get("clearanceStatus")
            or (last.response or {}).get("reportingStatus")
            or "ACCEPTED"
        )
        invoice.submission_state = "done"
    else:
        invoice.status = "rejected"
        invoice.platform_status = "REJECTED"
        invoice.submission_state = "failed"
    session.flush()
    return {
        "replayed": False,
        "ok": last.ok,
        "status": invoice.platform_status,
        "response": last.response,
        "attempts": attempt_no,
        "trace": recorded,
    }


def create_credit_note(
    session: Session,
    tenant: Tenant,
    user: User | None,
    original: Invoice,
    *,
    reason: str,
    lines: list[DraftLine] | None = None,
    ip: str = "",
    request_id: str = "",
) -> Invoice:
    if original.doc_type != "invoice":
        raise InvoicingError("A credit note must reference an invoice")
    if original.status == "draft":
        raise InvoicingError("Issue the original invoice first")

    credited = session.execute(
        select(func.coalesce(func.sum(Invoice.payable_total), 0)).where(
            Invoice.original_invoice_id == original.id,
            Invoice.doc_type == "credit_note",
            Invoice.status.in_(("issued", "cleared", "reported")),
        )
    ).scalar_one()
    remaining = round2(D(original.payable_total) - D(credited))

    if lines is None:
        # Full credit note: mirror the original lines.
        lines = [
            DraftLine(
                description_ar=line.description_ar,
                description_en=line.description_en,
                quantity=line.quantity,
                unit_price=line.unit_price,
                discount=line.discount_amount,
                tax_rate=line.tax_rate,
                tax_category=line.tax_category,
                unit_code=line.unit_code,
                item_code=line.item_code,
            )
            for line in original.lines
        ]
        payload = DraftPayload(
            doc_type="credit_note",
            subtype=original.subtype,
            customer_id=original.customer_id,
            currency=original.currency,
            prices_include_vat=original.prices_include_vat,
            document_discount=original.document_discount,
            note_ar=f"إشعار دائن مقابل الفاتورة {original.number}",
            note_en=f"Credit note against invoice {original.number}",
            payment_means_code=original.payment_means_code,
            lines=lines,
            original_invoice_id=original.id,
            reason=reason,
        )
        note = create_draft(session, tenant, user, payload, ip=ip, request_id=request_id)
    else:
        payload = DraftPayload(
            doc_type="credit_note",
            subtype=original.subtype,
            customer_id=original.customer_id,
            currency=original.currency,
            prices_include_vat=original.prices_include_vat,
            note_ar=f"إشعار دائن جزئي مقابل الفاتورة {original.number}",
            note_en=f"Partial credit note against invoice {original.number}",
            lines=lines,
            original_invoice_id=original.id,
            reason=reason,
        )
        note = create_draft(session, tenant, user, payload, ip=ip, request_id=request_id)

    if D(note.payable_total) > remaining:
        raise InvoicingError(
            f"The credit note ({note.payable_total}) exceeds what is still creditable "
            f"on {original.number} ({remaining})"
        )
    return note
