"""FastAPI application: Arabic-first UI, JSON API, and the ZATCA flows."""
from __future__ import annotations

import datetime as dt
import io
import json
from decimal import Decimal
from typing import Annotated

import qrcode
from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import BASE_DIR, settings
from .db import Base, SessionLocal, engine, get_db
from .i18n import direction, translate
from .models import (
    AuditLog, Customer, FxRate, Invoice, InvoiceLine, SubmissionAttempt, Tenant, User, utcnow,
)
from .money import D, round2
from .security import (
    SESSION_COOKIE, CurrentUser, create_session_token, find_user_by_email,
    hash_password, load_current_user, verify_password,
)
from .services import audit, hashing, invoicing, signing, tax, ubl, zatca_client
from .services.qr import decode_payload
from .tenancy import tenant_get, tenant_scope

app = FastAPI(
    title="Fatoora - ZATCA E-Invoicing",
    description=(
        "ZATCA Phase 2 e-invoicing: UBL 2.1 generation, invoice hash chain, "
        "XAdES cryptographic stamp, QR TLV, clearance and reporting submission "
        "with retry and idempotency. Sandbox configuration only."
    ),
    version=settings.version,
)
PUBLIC_PREFIXES = ("/static", "/login", "/healthz", "/docs", "/openapi.json", "/redoc")


class TenantContextMiddleware:
    """Resolve the session cookie once and hold the tenant context for the
    whole request, so every query and write is scoped before it runs.

    A pure ASGI middleware is used on purpose: a BaseHTTPMiddleware would run
    the endpoint in a child task, and sync endpoints run in a worker thread, so
    a contextvar set in a dependency does not reach the handler.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if any(path.startswith(p) for p in PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return
        from starlette.requests import Request as StarletteRequest

        request = StarletteRequest(scope, receive)
        session = SessionLocal()
        cu = load_current_user(request, session)
        if cu is None:
            session.close()
            if path.startswith("/api/"):
                response = JSONResponse({"detail": "Not authenticated"}, status_code=401)
                await response(scope, receive, send)
            else:
                response = RedirectResponse("/login", status_code=303)
                await response(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        state["cu"] = cu
        state["db"] = session
        try:
            with tenant_scope(cu.tenant_id, cu.actor):
                await self.app(scope, receive, send)
        finally:
            session.close()


app.add_middleware(TenantContextMiddleware)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def money(value, currency: str = "SAR") -> str:
    try:
        return f"{D(value):,.2f} {currency}"
    except Exception:
        return f"{value} {currency}"


def fmt_dt(value: dt.datetime | None) -> str:
    if not value:
        return "-"
    return value.strftime("%Y-%m-%d %H:%M")


def base_context(request: Request, cu: CurrentUser | None, **extra):
    lang = cu.lang if cu else (request.cookies.get("lang") or "ar")
    ctx = {
        "request": request,
        "cu": cu,
        "lang": lang,
        "dir": direction(lang),
        "t": lambda key: translate(key, lang),
        "money": money,
        "fmt_dt": fmt_dt,
        "settings": settings,
    }
    ctx.update(extra)
    return ctx


def render(request: Request, name: str, cu: CurrentUser | None, **extra) -> HTMLResponse:
    return templates.TemplateResponse(request, name, base_context(request, cu, **extra))


def wants_json(request: Request) -> bool:
    return request.url.path.startswith("/api/")


def audit_meta(request: Request) -> dict:
    return {
        "ip": request.client.host if request.client else "",
        "user_agent": request.headers.get("user-agent", ""),
        "request_id": request.headers.get("x-request-id", ""),
    }


async def require_user(request: Request) -> CurrentUser:
    cu = getattr(request.state, "cu", None)
    if cu is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return cu


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": settings.version, "zatca_mode": settings.zatca_mode}


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, db: Session = Depends(get_db)):
    if load_current_user(request, db):
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "login.html", None, error=None)


@app.post("/login")
def login_submit(
    request: Request,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    user = find_user_by_email(db, email)
    if not user or not verify_password(password, user.password_hash):
        with tenant_scope(user.tenant_id if user else 0, {"email": email, "role": "unknown"}):
            audit.record(db, action="auth.login.failed", entity_type="user",
                         entity_id=user.id if user else "", summary=f"Failed sign-in for {email}",
                         ip=request.client.host if request.client else "")
            db.commit()
        return render(request, "login.html", None, error=translate("login.error", request.cookies.get("lang", "ar")))
    user.last_login_at = utcnow()
    with tenant_scope(user.tenant_id, {"email": user.email, "role": user.role}):
        audit.record(db, action="auth.login", entity_type="user", entity_id=user.id,
                     summary=f"{user.email} signed in",
                     ip=request.client.host if request.client else "")
        db.commit()
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(SESSION_COOKIE, create_session_token(user), httponly=True, samesite="lax", max_age=60 * 60 * 12)
    response.set_cookie("lang", user.lang or "ar", samesite="lax")
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.post("/lang/{code}")
def set_lang(code: str, request: Request, db: Session = Depends(get_db)):
    code = "en" if code == "en" else "ar"
    referer = request.headers.get("referer") or "/dashboard"
    response = RedirectResponse(referer, status_code=303)
    response.set_cookie("lang", code, samesite="lax")
    cu = load_current_user(request, db)
    if cu:
        with tenant_scope(cu.tenant_id, cu.actor):
            cu.user.lang = code
            db.commit()
    return response


@app.get("/")
def root(cu: CurrentUser = Depends(require_user)):
    return RedirectResponse("/dashboard", status_code=303)


# --------------------------------------------------------------------------
# dashboard
# --------------------------------------------------------------------------
@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoices = list(db.execute(select(Invoice).order_by(Invoice.icv.desc())).scalars())
    issued = [i for i in invoices if i.status != "draft"]
    totals = {
        "count": len(issued),
        "sales": round2(sum((D(i.payable_total) for i in issued), D("0"))),
        "vat": round2(sum((D(i.tax_amount_total) for i in issued), D("0"))),
        "pending": len([i for i in invoices if i.status == "issued"]),
        "cleared": len([i for i in invoices if i.status in ("cleared", "reported")]),
        "rejected": len([i for i in invoices if i.status == "rejected"]),
        "drafts": len([i for i in invoices if i.status == "draft"]),
    }
    vat_rows: dict[tuple[str, Decimal], dict] = {}
    for inv in issued:
        for st in inv.tax_subtotals:
            key = (st.tax_category, D(st.tax_rate))
            row = vat_rows.setdefault(key, {"category": st.tax_category, "rate": D(st.tax_rate),
                                            "taxable": D("0"), "tax": D("0")})
            row["taxable"] += D(st.taxable_amount)
            row["tax"] += D(st.tax_amount)
    for row in vat_rows.values():
        row["taxable"] = round2(row["taxable"])
        row["tax"] = round2(row["tax"])
    recent_audit = list(db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(8)).scalars())
    return render(
        request, "dashboard.html", cu,
        totals=totals, invoices=invoices[:8], vat_rows=sorted(vat_rows.values(), key=lambda r: -float(r["tax"])),
        recent_audit=recent_audit,
    )


# --------------------------------------------------------------------------
# invoices
# --------------------------------------------------------------------------
@app.get("/invoices", response_class=HTMLResponse)
def invoice_list(
    request: Request,
    status_filter: str = "",
    q: str = "",
    cu: CurrentUser = Depends(require_user),
    db: Session = Depends(get_db),
):
    stmt = select(Invoice).order_by(Invoice.icv.desc())
    if status_filter:
        stmt = stmt.where(Invoice.status == status_filter)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (Invoice.number.ilike(like))
            | (Invoice.customer_name_ar.ilike(like))
            | (Invoice.customer_name_en.ilike(like))
        )
    invoices = list(db.execute(stmt).scalars())
    return render(request, "invoices.html", cu, invoices=invoices, status_filter=status_filter, q=q)


@app.get("/invoices/new", response_class=HTMLResponse)
def invoice_new(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    customers = list(db.execute(select(Customer).where(Customer.is_active.is_(True))).scalars())
    from .services.fx import DEFAULT_RATES

    rates = {code: str(rate) for code, rate in DEFAULT_RATES.items()}
    return render(request, "invoice_new.html", cu, customers=customers, rates=rates)


def _parse_lines(form) -> list[invoicing.DraftLine]:
    lines: list[invoicing.DraftLine] = []
    descriptions = form.getlist("line_description")
    quantities = form.getlist("line_quantity")
    prices = form.getlist("line_price")
    discounts = form.getlist("line_discount")
    rates = form.getlist("line_tax_rate")
    for i, desc in enumerate(descriptions):
        if not (desc or "").strip():
            continue
        lines.append(invoicing.DraftLine(
            description_ar=desc.strip(),
            description_en=desc.strip(),
            quantity=D(quantities[i] or "1"),
            unit_price=D(prices[i] or "0"),
            discount=D(discounts[i] or "0"),
            tax_rate=D(rates[i] or "0.15"),
            tax_category="S",
        ))
    return lines


@app.post("/invoices")
async def invoice_create(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    form = await request.form()
    payload = invoicing.DraftPayload(
        subtype=form.get("subtype", "standard"),
        customer_id=int(form["customer_id"]) if form.get("customer_id") else None,
        currency=form.get("currency", "SAR"),
        prices_include_vat=bool(form.get("prices_include_vat")),
        document_discount=D(form.get("document_discount") or "0"),
        prepaid_amount=D(form.get("prepaid_amount") or "0"),
        note_ar=form.get("note_ar", ""),
        note_en=form.get("note_en", ""),
        payment_means_code=form.get("payment_means_code", "30"),
        lines=_parse_lines(form),
    )
    try:
        invoice = invoicing.create_draft(db, cu.tenant, cu.user, payload, **audit_meta(request))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        customers = list(db.execute(select(Customer)).scalars())
        return render(request, "invoice_new.html", cu, customers=customers, rates={}, error=str(exc))
    return RedirectResponse(f"/invoices/{invoice.id}", status_code=303)


@app.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    attempts = list(db.execute(
        select(SubmissionAttempt).where(SubmissionAttempt.invoice_id == invoice.id)
        .order_by(SubmissionAttempt.attempt_no)
    ).scalars())
    events = audit.timeline(db, "invoice", invoice.id)
    verification = signing.verify_document(invoice.xml_body.encode()) if invoice.xml_body else None
    qr_fields = decode_payload(invoice.qr_payload) if invoice.qr_payload else {}
    original = tenant_get(db, Invoice, invoice.original_invoice_id) if invoice.original_invoice_id else None
    notes = list(db.execute(
        select(Invoice).where(Invoice.original_invoice_id == invoice.id).order_by(Invoice.icv)
    ).scalars())
    platform = json.loads(invoice.platform_response) if invoice.platform_response else None
    return render(
        request, "invoice_detail.html", cu,
        invoice=invoice, attempts=attempts, events=events, verification=verification,
        qr_fields=qr_fields, original=original, notes=notes, platform=platform,
        submission=zatca_client.submission_kind(invoice),
    )


@app.post("/invoices/{invoice_id}/issue")
def invoice_issue(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    try:
        invoicing.issue_invoice(db, invoice, cu.tenant, **audit_meta(request))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise HTTPException(400, str(exc))
    return RedirectResponse(f"/invoices/{invoice.id}", status_code=303)


@app.post("/invoices/{invoice_id}/submit")
def invoice_submit(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    try:
        result = invoicing.submit_invoice(
            db, invoice, cu.tenant,
            ip=request.client.host if request.client else "",
            request_id=request.headers.get("x-request-id", ""),
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise HTTPException(400, str(exc))
    if wants_json(request):
        return result
    return RedirectResponse(f"/invoices/{invoice.id}", status_code=303)


@app.post("/invoices/{invoice_id}/credit-note")
async def invoice_credit_note(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    form = await request.form()
    reason = form.get("reason") or "إشعار دائن / Credit note"
    try:
        note = invoicing.create_credit_note(db, cu.tenant, cu.user, invoice, reason=reason, **audit_meta(request))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise HTTPException(400, str(exc))
    return RedirectResponse(f"/invoices/{note.id}", status_code=303)


@app.get("/invoices/{invoice_id}/xml")
def invoice_xml(invoice_id: int, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None or not invoice.xml_body:
        raise HTTPException(404, "No signed XML for this invoice")
    return Response(
        content=invoice.xml_body,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{invoice.number}.xml"'},
    )


@app.get("/invoices/{invoice_id}/qr.png")
def invoice_qr(invoice_id: int, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None or not invoice.qr_payload:
        raise HTTPException(404, "No QR payload for this invoice")
    img = qrcode.make(invoice.qr_payload)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="image/png")


@app.get("/invoices/{invoice_id}/verify")
def invoice_verify(invoice_id: int, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None or not invoice.xml_body:
        raise HTTPException(404, "Nothing to verify")
    report = signing.verify_document(invoice.xml_body.encode())
    report["stored_hash"] = invoice.hash
    report["recomputed_hash"] = hashing.invoice_hash_from_xml(invoice.xml_body.encode())
    return report


# --------------------------------------------------------------------------
# customers, audit, settings
# --------------------------------------------------------------------------
@app.get("/customers", response_class=HTMLResponse)
def customers(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    rows = list(db.execute(select(Customer).order_by(Customer.id.desc())).scalars())
    return render(request, "customers.html", cu, customers=rows)


@app.post("/customers")
async def customer_create(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    form = await request.form()
    customer = Customer(
        tenant_id=cu.tenant_id,
        name_ar=form.get("name_ar", ""),
        name_en=form.get("name_en", ""),
        vat_number=form.get("vat_number", ""),
        crn=form.get("crn", ""),
        street=form.get("street", ""),
        building=form.get("building", ""),
        district=form.get("district", ""),
        city=form.get("city", ""),
        postal_code=form.get("postal_code", ""),
        email=form.get("email", ""),
        phone=form.get("phone", ""),
        is_company=bool(form.get("is_company")),
    )
    db.add(customer)
    db.flush()
    audit.record(db, action="customer.create", entity_type="customer", entity_id=customer.id,
                 summary=f"Customer {customer.name_ar} created", after={"name": customer.name_ar},
                 **audit_meta(request))
    db.commit()
    return RedirectResponse("/customers", status_code=303)


@app.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, action_filter: str = "", cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(300)
    if action_filter:
        stmt = stmt.where(AuditLog.action.ilike(f"{action_filter}%"))
    rows = list(db.execute(stmt).scalars())
    actions = list(db.execute(select(AuditLog.action).distinct().order_by(AuditLog.action)).scalars())
    return render(request, "audit.html", cu, rows=rows, actions=actions, action_filter=action_filter)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    material = signing.load_key_material(cu.tenant.slug)
    cert = signing.cert_summary(material.certificate) if material else None
    rates = list(db.execute(select(FxRate).order_by(FxRate.id.desc()).limit(20)).scalars())
    csr_preview = None
    if material:
        csr_preview = signing.build_csr(
            material, common_name=f"{cu.tenant.slug}-EGS-01",
            organization=cu.tenant.name_en or cu.tenant.name_ar,
            organizational_unit="Riyadh Branch", vat_number=cu.tenant.vat_number,
            address=f"{cu.tenant.building} {cu.tenant.street}, {cu.tenant.city}",
        )
    return render(request, "settings.html", cu, cert=cert, rates=rates, csr_preview=csr_preview)


@app.post("/settings")
async def settings_save(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    form = await request.form()
    tenant = cu.tenant
    before = {"name_ar": tenant.name_ar, "vat_number": tenant.vat_number, "city": tenant.city}
    for field in ("name_ar", "name_en", "vat_number", "crn", "street", "building",
                  "district", "city", "postal_code", "invoice_prefix"):
        if form.get(field) is not None:
            setattr(tenant, field, form.get(field))
    after = {"name_ar": tenant.name_ar, "vat_number": tenant.vat_number, "city": tenant.city}
    audit.record(db, action="settings.update", entity_type="tenant", entity_id=tenant.id,
                 summary="Company profile updated", before=before, after=after, **audit_meta(request))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/certificate")
def settings_generate_cert(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    tenant = cu.tenant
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
    audit.record(db, action="certificate.generate", entity_type="tenant", entity_id=tenant.id,
                 summary="Demo cryptographic stamp certificate generated",
                 after={"serial": tenant.cert_serial, "fingerprint": tenant.cert_fingerprint},
                 **audit_meta(request))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/onboard")
def settings_onboard(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    """Run ZATCA's compliance onboarding against the configured sandbox."""
    tenant = cu.tenant
    material = signing.load_key_material(tenant.slug)
    if material is None:
        material = signing.generate_key_material(
            common_name=f"{tenant.slug}-EGS-01", organization=tenant.name_en or tenant.name_ar,
            organizational_unit="Riyadh Branch", vat_number=tenant.vat_number,
        )
        signing.save_key_material(material, tenant.slug)
    csr = signing.build_csr(
        material, common_name=f"{tenant.slug}-EGS-01",
        organization=tenant.name_en or tenant.name_ar, organizational_unit="Riyadh Branch",
        vat_number=tenant.vat_number,
        address=f"{tenant.building} {tenant.street}, {tenant.city}",
    )
    client = zatca_client.HttpZatcaClient(settings.zatca_sandbox_url)
    result = client.request_compliance_csid(csr, settings.zatca_otp)
    body = result.response or {}
    tenant.csid_request_id = body.get("requestID") or tenant.csid_request_id
    tenant.csid_binary_token = body.get("binarySecurityToken") or tenant.csid_binary_token
    tenant.csid_secret = body.get("secret") or tenant.csid_secret
    tenant.csid_type = "compliance" if result.ok else tenant.csid_type
    tenant.csid_obtained_at = utcnow() if result.ok else tenant.csid_obtained_at
    audit.record(db, action="zatca.onboard", entity_type="tenant", entity_id=tenant.id,
                 summary=f"Compliance CSID request -> HTTP {result.http_status}",
                 after={"status": result.http_status, "disposition": body.get("dispositionMessage", "")},
                 **audit_meta(request))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------
@app.get("/api/v1/summary")
def api_summary(cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoices = list(db.execute(select(Invoice)).scalars())
    return {
        "tenant": {"slug": cu.tenant.slug, "vat_number": cu.tenant.vat_number},
        "invoices": len(invoices),
        "by_status": {
            status: len([i for i in invoices if i.status == status])
            for status in ("draft", "issued", "cleared", "reported", "rejected")
        },
        "sales_total": str(round2(sum((D(i.payable_total) for i in invoices if i.status != "draft"), D("0")))),
        "vat_total": str(round2(sum((D(i.tax_amount_total) for i in invoices if i.status != "draft"), D("0")))),
    }


@app.get("/api/v1/invoices")
def api_invoices(cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    rows = list(db.execute(select(Invoice).order_by(Invoice.icv.desc())).scalars())
    return [
        {
            "id": i.id, "number": i.number, "uuid": i.uuid, "icv": i.icv,
            "type": i.doc_type, "subtype": i.subtype, "status": i.status,
            "issue_date": i.issue_date.isoformat(), "currency": i.currency,
            "total": str(i.payable_total), "vat": str(i.tax_amount_total),
            "hash": i.hash, "platform_status": i.platform_status,
        }
        for i in rows
    ]


@app.get("/api/v1/invoices/{invoice_id}")
def api_invoice(invoice_id: int, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    return {
        "id": invoice.id, "number": invoice.number, "uuid": invoice.uuid, "icv": invoice.icv,
        "status": invoice.status, "hash": invoice.hash, "previous_hash": invoice.previous_hash,
        "qr": invoice.qr_payload,
        "totals": {
            "line_extension": str(invoice.line_extension_total),
            "tax_exclusive": str(invoice.tax_exclusive_total),
            "tax": str(invoice.tax_amount_total),
            "tax_inclusive": str(invoice.tax_inclusive_total),
            "payable": str(invoice.payable_total),
            "tax_sar": str(invoice.tax_amount_sar),
        },
        "fx": {"rate": str(invoice.fx_rate), "source": invoice.fx_rate_source,
               "captured_at": invoice.fx_captured_at.isoformat() if invoice.fx_captured_at else None},
        "platform": json.loads(invoice.platform_response) if invoice.platform_response else None,
    }


@app.post("/api/v1/invoices")
async def api_create_invoice(request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    body = await request.json()
    payload = invoicing.DraftPayload(
        subtype=body.get("subtype", "standard"),
        customer_id=body.get("customer_id"),
        currency=body.get("currency", "SAR"),
        prices_include_vat=bool(body.get("prices_include_vat")),
        document_discount=D(str(body.get("document_discount", 0))),
        note_ar=body.get("note_ar", ""),
        lines=[
            invoicing.DraftLine(
                description_ar=line.get("description", ""),
                description_en=line.get("description", ""),
                quantity=D(str(line.get("quantity", 1))),
                unit_price=D(str(line.get("unit_price", 0))),
                discount=D(str(line.get("discount", 0))),
                tax_rate=D(str(line.get("tax_rate", "0.15"))),
            )
            for line in body.get("lines", [])
        ],
    )
    invoice = invoicing.create_draft(db, cu.tenant, cu.user, payload, **audit_meta(request))
    db.commit()
    return JSONResponse({"id": invoice.id, "number": invoice.number, "total": str(invoice.payable_total)}, status_code=201)


@app.post("/api/v1/invoices/{invoice_id}/issue")
def api_issue(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    invoicing.issue_invoice(db, invoice, cu.tenant, **audit_meta(request))
    db.commit()
    return {"id": invoice.id, "status": invoice.status, "hash": invoice.hash, "verified": invoice.signature_verified}


@app.post("/api/v1/invoices/{invoice_id}/submit")
def api_submit(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    result = invoicing.submit_invoice(
        db, invoice, cu.tenant,
        ip=request.client.host if request.client else "",
    )
    db.commit()
    return result


@app.post("/api/v1/invoices/{invoice_id}/credit-note")
def api_credit_note(invoice_id: int, request: Request, cu: CurrentUser = Depends(require_user), db: Session = Depends(get_db)):
    invoice = tenant_get(db, Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    note = invoicing.create_credit_note(db, cu.tenant, cu.user, invoice, reason="Credit note via API")
    db.commit()
    return {"id": note.id, "number": note.number, "doc_type": note.doc_type}
