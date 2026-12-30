"""ZATCA integration clients.

Three modes, selected by ZATCA_MODE:

* ``simulator`` - a local validator that applies the same business rules the
  platform applies (hash match, QR presence, VAT number shape, billing
  reference on notes, totals arithmetic) and answers with a ZATCA-shaped
  payload. It can be told to fail the first N attempts so the retry path is
  demonstrable and testable without the network.
* ``sandbox`` - ZATCA's developer portal, with a compliance CSID obtained from
  the onboarding flow (see ``onboard``).
* ``production`` - the core gateway. Requires a production CSID; not reachable
  from this project, by design.

The HTTP contract is the one ZATCA documents: JSON body
``{"invoiceHash", "uuid", "invoice"}`` where ``invoice`` is the base64 of the
signed XML, HTTP Basic auth built from the CSID token and secret, and
``Accept-Version: V2``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Callable

import httpx
from lxml import etree

from ..config import settings
from . import hashing, qr, signing
from ..money import D, round2

NS = hashing.NS


@dataclass
class SubmissionResult:
    ok: bool
    retryable: bool
    http_status: int | None = None
    response: dict | None = None
    error: str = ""
    endpoint: str = ""
    duration_ms: int = 0


def _el(root, path):
    return root.find(path, namespaces=NS)


def validate_invoice_xml(xml_bytes: bytes) -> tuple[list[dict], list[dict]]:
    """Business-rule checks mirroring the ZATCA validation messages.

    Returns (errors, warnings), each a list of ZATCA-shaped message dicts.
    """
    errors: list[dict] = []
    warnings: list[dict] = []

    def err(code: str, message: str, category: str = "BR-KSA") -> None:
        errors.append({"type": "ERROR", "code": code, "category": category,
                       "message": message, "status": "ERROR"})

    try:
        root = etree.fromstring(xml_bytes)
    except etree.XMLSyntaxError as exc:
        err("XSD_ZATCA_INVALID", f"XML is not well formed: {exc}", "XSD validation")
        return errors, warnings

    root_tag = etree.QName(root).localname
    if root_tag not in ("Invoice", "CreditNote"):
        err("BR-KSA-05", f"Unexpected root element {root_tag}")

    code_node = _el(root, "cbc:InvoiceTypeCode")
    if code_node is None:
        code_node = _el(root, "cbc:CreditNoteTypeCode")
    if code_node is None:
        err("BR-KSA-05", "Invoice type code is missing")
    else:
        name = code_node.get("name", "")
        if len(name) != 7 or not name.isdigit():
            err("BR-KSA-06", "Invoice transaction code must be 7 digits (NNPNESB)")
        if name[:2] not in ("01", "02"):
            err("BR-KSA-06", "Invoice subtype must be 01 (standard) or 02 (simplified)")

    seller_vat = _el(
        root,
        "cac:AccountingSupplierParty/cac:Party/cac:PartyTaxScheme/cbc:CompanyID",
    )
    if seller_vat is None or not seller_vat.text:
        err("BR-KSA-39", "Seller VAT registration number is missing")
    elif len(seller_vat.text) != 15 or not seller_vat.text.isdigit() \
            or not seller_vat.text.startswith("3") or not seller_vat.text.endswith("3"):
        err("BR-KSA-40", "Seller VAT number must be 15 digits, starting and ending with 3")

    building = _el(
        root,
        "cac:AccountingSupplierParty/cac:Party/cac:PostalAddress/cbc:BuildingNumber",
    )
    if building is None or not building.text or len(building.text) != 4 or not building.text.isdigit():
        err("BR-KSA-37", "Seller building number must be 4 digits")

    pih = root.xpath(
        "//cac:AdditionalDocumentReference[cbc:ID='PIH']/cac:Attachment/cbc:EmbeddedDocumentBinaryObject",
        namespaces=NS,
    )
    if not pih or not (pih[0].text or "").strip():
        err("BR-KSA-61", "Previous invoice hash (PIH) is missing")

    qr_nodes = root.xpath(
        "//cac:AdditionalDocumentReference[cbc:ID='QR']/cac:Attachment/cbc:EmbeddedDocumentBinaryObject",
        namespaces=NS,
    )
    if not qr_nodes or not (qr_nodes[0].text or "").strip():
        err("BR-KSA-27", "QR code is missing")
    else:
        try:
            decoded = qr.decode_payload(qr_nodes[0].text.strip())
            for tag in (1, 2, 3, 4, 5):
                if tag not in decoded or not decoded[tag]:
                    err("BR-KSA-27", f"QR payload is missing TLV field {tag}")
        except Exception:
            err("BR-KSA-27", "QR payload is not valid base64 TLV")

    icv = root.xpath(
        "//cac:AdditionalDocumentReference[cbc:ID='ICV']/cbc:UUID", namespaces=NS
    )
    if not icv or not (icv[0].text or "").isdigit():
        err("BR-KSA-33", "Invoice counter value (ICV) is missing or not numeric")

    code_value = code_node.text if code_node is not None else ""
    if code_value in ("381", "383"):
        billing = _el(root, "cac:BillingReference/cac:InvoiceDocumentReference/cbc:ID")
        if billing is None or not (billing.text or "").strip():
            err("BR-KSA-56", "Credit and debit notes must reference the original invoice ID")

    if code_node is not None and code_node.get("name", "")[:2] == "02":
        if not root.xpath("//ds:Signature", namespaces={"ds": signing.DS}):
            err("BR-KSA-60", "Simplified invoices must carry the cryptographic stamp")

    # Totals arithmetic (BR-CO-10..15).
    def amount(path: str):
        node = _el(root, path)
        return D(node.text) if node is not None and node.text else None

    line_extension = amount("cac:LegalMonetaryTotal/cbc:LineExtensionAmount")
    tax_exclusive = amount("cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount")
    tax_inclusive = amount("cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount")
    payable = amount("cac:LegalMonetaryTotal/cbc:PayableAmount")
    tax_amount = amount("cac:TaxTotal/cbc:TaxAmount")
    allowance = amount("cac:LegalMonetaryTotal/cbc:AllowanceTotalAmount") or D("0")
    prepaid = amount("cac:LegalMonetaryTotal/cbc:PrepaidAmount") or D("0")
    rounding = amount("cac:LegalMonetaryTotal/cbc:PayableRoundingAmount") or D("0")

    if None not in (line_extension, tax_exclusive) and round2(line_extension - allowance) != tax_exclusive:
        err("BR-CO-11", "TaxExclusiveAmount must equal LineExtensionAmount minus AllowanceTotalAmount", "EN16931")
    if None not in (tax_exclusive, tax_amount, tax_inclusive) and round2(tax_exclusive + tax_amount) != tax_inclusive:
        err("BR-CO-13", "TaxInclusiveAmount must equal TaxExclusiveAmount plus TaxAmount", "EN16931")
    if None not in (tax_inclusive, payable) and round2(tax_inclusive - prepaid + rounding) != payable:
        err("BR-CO-15", "PayableAmount must equal TaxInclusiveAmount minus prepaid plus rounding", "EN16931")

    subtotal_sum = sum(
        D(node.text) for node in root.xpath("//cac:TaxTotal/cac:TaxSubtotal/cbc:TaxAmount", namespaces=NS)
        if node.text
    )
    if tax_amount is not None and round2(subtotal_sum) != tax_amount:
        err("BR-CO-14", "TaxAmount must equal the sum of the tax subtotal amounts", "EN16931")

    # Hash integrity.
    stored_hash = None
    sig_digest = root.xpath(
        "//ds:Reference[@Id='Reference-ID-1']/ds:DigestValue",
        namespaces={"ds": signing.DS},
    )
    if sig_digest:
        stored_hash = sig_digest[0].text
        if stored_hash != hashing.invoice_hash(root):
            err("BR-KSA-26", "Invoice hash does not match the document content")

    if not root.xpath("//ds:Signature", namespaces={"ds": signing.DS}):
        warnings.append({
            "type": "WARNING", "code": "BR-KSA-60", "category": "BR-KSA",
            "message": "Standard invoice submitted without a cryptographic stamp",
            "status": "WARNING",
        })
    return errors, warnings


class SimulatorClient:
    """Deterministic local stand-in for the ZATCA gateway."""

    endpoint_name = "simulator"

    def __init__(self, fail_first: int = 0):
        self.fail_first = fail_first
        self.calls = 0

    def submit(self, *, xml_bytes: bytes, invoice_hash: str, uuid: str, kind: str) -> SubmissionResult:
        started = time.perf_counter()
        self.calls += 1
        if self.calls <= self.fail_first:
            return SubmissionResult(
                ok=False,
                retryable=True,
                http_status=503,
                error="Simulated upstream failure (503) to exercise the retry path",
                endpoint=self.endpoint_name,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        errors, warnings = validate_invoice_xml(xml_bytes)
        body = {
            "validationResults": {
                "infoMessages": [
                    {
                        "type": "INFO",
                        "code": "XSD_ZATCA_VALID",
                        "category": "XSD validation",
                        "message": "XSD validation passed",
                        "status": "PASS",
                    }
                ],
                "warningMessages": warnings,
                "errorMessages": errors,
                "status": "PASS" if not errors else "ERROR",
            },
            "requestID": hashlib.sha256((uuid + invoice_hash).encode()).hexdigest()[:16],
        }
        if kind == "clearance":
            body["clearanceStatus"] = "CLEARED" if not errors else "NOT_CLEARED"
            if not errors:
                body["clearedInvoice"] = base64.b64encode(xml_bytes).decode()
        else:
            body["reportingStatus"] = "REPORTED" if not errors else "NOT_REPORTED"

        return SubmissionResult(
            ok=not errors,
            retryable=False,
            http_status=200 if not errors else 400,
            response=body,
            error="" if not errors else f"{len(errors)} validation error(s)",
            endpoint=self.endpoint_name,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )


class HttpZatcaClient:
    """Real HTTP client for ZATCA's sandbox, simulation and production gateways."""

    def __init__(
        self,
        base_url: str,
        *,
        csid_token: str = "",
        csid_secret: str = "",
        timeout: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.csid_token = csid_token
        self.csid_secret = csid_secret
        self.timeout = timeout or settings.zatca_request_timeout
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=self.timeout, transport=self._transport)

    def _auth_headers(self, *, otp: str | None = None) -> dict:
        headers = {"Accept-Version": "V2", "Content-Type": "application/json"}
        if otp:
            headers["OTP"] = otp
        elif self.csid_token:
            raw = f"{self.csid_token}:{self.csid_secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        return headers

    def _post(self, path: str, payload: dict, *, otp: str | None = None) -> SubmissionResult:
        started = time.perf_counter()
        url = f"{self.base_url}{path}"
        try:
            with self._client() as client:
                resp = client.post(url, json=payload, headers=self._auth_headers(otp=otp))
            duration = int((time.perf_counter() - started) * 1000)
            try:
                body = resp.json()
            except Exception:
                body = {"raw": resp.text[:2000]}
            retryable = resp.status_code in (408, 425, 429) or resp.status_code >= 500
            return SubmissionResult(
                ok=resp.status_code in (200, 201, 202),
                retryable=retryable,
                http_status=resp.status_code,
                response=body,
                error="" if resp.status_code < 400 else resp.text[:400],
                endpoint=path,
                duration_ms=duration,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            return SubmissionResult(
                ok=False,
                retryable=True,
                http_status=None,
                error=f"{type(exc).__name__}: {exc}",
                endpoint=path,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

    def submit(self, *, xml_bytes: bytes, invoice_hash: str, uuid: str, kind: str) -> SubmissionResult:
        path = "/invoices/clearance/single" if kind == "clearance" else "/invoices/reporting/single"
        payload = {
            "invoiceHash": invoice_hash,
            "uuid": uuid,
            "invoice": base64.b64encode(xml_bytes).decode(),
        }
        result = self._post(path, payload)
        result.endpoint = path
        return result

    # ---- onboarding -------------------------------------------------------
    def request_compliance_csid(self, csr_b64: str, otp: str) -> SubmissionResult:
        return self._post("/compliance", {"csr": csr_b64}, otp=otp)

    def compliance_check(self, xml_bytes: bytes, invoice_hash: str, uuid: str) -> SubmissionResult:
        return self._post(
            "/compliance/invoices",
            {
                "invoiceHash": invoice_hash,
                "uuid": uuid,
                "invoice": base64.b64encode(xml_bytes).decode(),
            },
        )

    def request_production_csid(self, compliance_request_id: str) -> SubmissionResult:
        return self._post(
            "/production/csids", {"compliance_request_id": compliance_request_id}
        )


def build_client(mode: str | None = None, *, tenant=None, fail_first: int = 0):
    mode = mode or settings.zatca_mode
    if mode == "sandbox":
        token = getattr(tenant, "csid_binary_token", "") or ""
        secret = getattr(tenant, "csid_secret", "") or ""
        return HttpZatcaClient(settings.zatca_sandbox_url, csid_token=token, csid_secret=secret)
    if mode == "production":
        token = getattr(tenant, "csid_binary_token", "") or ""
        secret = getattr(tenant, "csid_secret", "") or ""
        return HttpZatcaClient(settings.zatca_production_url, csid_token=token, csid_secret=secret)
    return SimulatorClient(fail_first=fail_first)


def submission_kind(invoice) -> str:
    """Simplified invoices are reported, standard invoices are cleared."""
    return "reporting" if invoice.subtype == "simplified" else "clearance"
