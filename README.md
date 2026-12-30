# Fatoora — ZATCA e-invoicing (Phase 2), built to the specification

An end-to-end Saudi e-invoicing system: issue standard (B2B) and simplified (B2C)
tax invoices, build the UBL 2.1 document ZATCA requires, hash and sign it, print
the QR code, submit it to the ZATCA gateway with retries, and keep an auditable
record of every step.

Arabic-first interface (RTL) with an English toggle, per-company data isolation,
credit/debit notes, multi-currency with the exchange rate frozen at issue time,
and an append-only audit trail.

![Dashboard](docs/screenshots/02-dashboard-ar.png)

---

## Compliance statement — read this first

This project is **not ZATCA-certified** and does not claim to be. It implements
the technical specification faithfully and runs against ZATCA's sandbox
configuration. Real production onboarding needs credentials this project does not
have.

| Area | Status | Detail |
| --- | --- | --- |
| UBL 2.1 document structure, element order, cardinalities | **Implemented** | Follows the ZATCA XML Implementation Standard v1.2 (BT/BG list, KSA rules) |
| Invoice type code `NNPNESB` (01 standard / 02 simplified) | **Implemented** | BR-KSA-06; credit note 381 on a `CreditNote` root, debit note 383 |
| VAT arithmetic and rounding | **Implemented** | Half-up to 2 decimals; category VAT rounded once at document level, not summed from lines (chapter 10) |
| Invoice hash + ICV + PIH chain | **Implemented** | BR-KSA-26 transform: drop `UBLExtensions`, the QR reference and `cac:Signature`, canonicalise, SHA-256, base64 |
| QR code, TLV tags 1–5 | **Implemented** | Seller name, VAT number, ISO-8601 timestamp, total with VAT, VAT total |
| QR tags 6–9 (hash, signature, public key, CA signature) | **Implemented** | Added when the document is stamped; tag 6 carries the raw 32-byte digest |
| XAdES B-B cryptographic stamp, ECDSA P-256 | **Implemented structure, self-signed certificate** | Enveloped XAdES with the two references, `SigningCertificateV2`, UBL signature wrapper IDs. The key pair and certificate are generated locally; ZATCA's CA issues the real one during onboarding |
| Clearance (standard) and reporting (simplified) submission | **Implemented** | JSON body, Basic auth, `Accept-Version: V2`, retry with backoff, idempotency |
| Platform validation results | **Simulated locally** | The simulator applies the same business rules (hash match, QR presence, VAT number shape, billing reference, totals arithmetic) and answers in ZATCA's response shape. ZATCA's own XSD + Schematron validation is not run here |
| Compliance CSID / production CSID onboarding | **Implemented; sandbox rejected our CSR** | CSR in ZATCA's subject profile and the full `/compliance` → CCSID → `/production/csids` flow exist. See the note below: the gateway answered `400 Invalid Request`, so no CCSID was issued |
| Production CSID, ZATCA-issued certificate, CR/VAT credentials | **Not present** | Required before any real invoice can be cleared or reported |

**The sandbox was attempted, not assumed.** `scripts/onboard_sandbox.py` builds the
CSR and posts it to ZATCA's developer portal. On 30 December 2026 the gateway
answered `HTTP 400 Invalid Request` for three CSR variants (with and without the
SAN directory name and the Microsoft certificate-template extension). A
compliance CSID is issued against an OTP that ZATCA generates in the Fatoora
portal for a registered VAT number, and this project has no such VAT number, so
the flow stops there. That is why the default mode is the local simulator and
why the submission path is tested against it rather than claimed against the
live gateway.

Two implementation notes that matter to an auditor:

- **Canonicalisation.** The specification asks for C14N 1.1. libxml2 exposes
  C14N 1.0 and 2.0 only. For a document with no `xml:base` or `xml:id`
  attributes the three produce identical bytes, which is true for every
  document this system generates. The choice is in `app/services/hashing.py`.
- **The first PIH.** ZATCA publishes the constant
  `NWZlY2ViNjZmZmM4NmYzOGQ5NTI3ODZjNmQ2OTZjNzljMmRiYzIzOWRkNGU5MWI0NjcyOWQ3M2EyN2ZiNTdlOQ==`
  for the first invoice in a chain. It is the base64 of the hex SHA-256 of the
  character `0`. Later links use the previous invoice's own hash.

---

## What it does

**Documents**
- Standard tax invoice (B2B, cleared before it reaches the buyer) and simplified
  tax invoice (B2C, reported within 24 hours).
- Credit notes and debit notes that reference the original invoice by number and
  UUID, with a guard that stops credits from exceeding what is still creditable.
- Line discounts and document-level discounts (allocated across lines with the
  largest-remainder method, so the parts always add back to the total).
- Prices excluding or including VAT (back-calculation for B2C shelves).
- Zero-rated, exempt and out-of-scope categories alongside the standard 15%.
- Foreign currency with the SAR equivalent; the rate, its source and the moment
  it was captured are written onto the invoice and never recomputed.

**Technical**
- UBL 2.1 XML, downloadable per document, with the invoice type code, ICV, PIH
  and QR references ZATCA expects.
- Invoice hash and a chain across documents (`ICV` 1..n, `PIH` = previous hash).
- XAdES B-B enveloped signature, ECDSA P-256, with a local verifier that
  re-checks both digests and the signature and reports each one.
- QR code image generated from the TLV payload; the payload is also shown field
  by field in the UI so a reviewer can decode it without a scanner.
- Submission with exponential backoff and jitter, a per-document idempotency key,
  and every attempt stored with its HTTP status, duration and response body.
- Multi-tenancy enforced in the data layer: a query without a tenant context is
  refused, a write to another tenant raises, and the API returns 404 (not 403)
  so a second company cannot even probe for the first company's documents.
- Append-only audit log: who, when, what changed, before and after. The model
  refuses updates and deletes.

## How a document is produced

```
draft ──► totals (tax.py) ──► UBL 2.1 (ubl.py) ──► hash (hashing.py)
                                                        │
                        ┌───────────────────────────────┘
                        ▼
             XAdES stamp (signing.py)  ──► QR TLV 1–9 (qr.py)
                        │
                        ▼
             signed XML + stored hash ──► submission (zatca_client.py)
                                              │
                          retry/backoff ◄─────┤
                                              ▼
                                   platform response stored
```

The QR value is written after signing on purpose: the signature covers the
document *without* the QR reference, so filling the QR in cannot invalidate the
stamp. The test suite asserts exactly that.

## Design decisions worth defending

1. **VAT is rounded once, at document level.** Three lines of 33.333 give line
   VAT of 5.00 each (15.00 in total) but the document VAT is 15.00 computed from
   the exact base of 99.999. The one-halala difference is expected; summing
   rounded line amounts is what the standard forbids.
2. **The hash ignores the QR and the signature.** Removing those nodes before
   hashing is what lets the QR carry the hash that describes the document that
   carries the QR.
3. **A retry is the same document.** UUID, hash and idempotency key are fixed at
   issue time, so a transport retry cannot create a duplicate at ZATCA. A second
   submit of an accepted invoice returns the stored response without a network
   call.
4. **FX is a snapshot, not a lookup.** `fx_rate`, `fx_rate_source` and
   `fx_captured_at` live on the invoice row. A later rate change cannot move the
   SAR figure of a document that was already issued.
5. **Tenant isolation fails closed.** No tenant in context means the query raises
   instead of returning every company's rows.
6. **The audit log is append-only at the ORM layer**, so no route, script or
   future feature can quietly rewrite history.

## Run it

### Docker (recommended)

```bash
docker compose up --build
# http://localhost:8000
```

The container seeds a demo company on first boot. To run against Postgres:

```bash
DATABASE_URL=postgresql+psycopg://zatca:zatca@db:5432/zatca docker compose --profile postgres up --build
```

### Local

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python scripts/seed.py --reset
uvicorn app.main:app --reload
```

### Demo accounts

| Company | Email | Password |
| --- | --- | --- |
| شركة الندى للتجارة (Al Nada Trading) | `owner@alnada.sa` | `Zatca@2026` |
| مؤسسة الواحة التجارية (Al Waha) | `owner@alwaha.sa` | `Zatca@2026` |

Sign in as Al Nada, open an invoice, and try the flow: issue → submit → inspect
the stamp, the QR fields and the platform response. Sign in as Al Waha and paste
Al Nada's invoice URL: you get a 404.

### Tests

```bash
python -m pytest -q          # 72 tests
```

The suite covers the tax arithmetic (including the document-level rounding
rule), the UBL structure and business rules, the QR TLV encoding, the hash and
the chain, signature verification and tamper detection, retry/backoff timing,
idempotency, credit-note linkage, the FX snapshot, tenant isolation at the ORM
and HTTP layers, the audit trail, and the full HTTP lifecycle.

## API

Interactive docs at `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/summary` | Counts, sales and VAT for the signed-in company |
| GET | `/api/v1/invoices` | List documents |
| POST | `/api/v1/invoices` | Create a draft |
| POST | `/api/v1/invoices/{id}/issue` | Build, hash, sign, stamp |
| POST | `/api/v1/invoices/{id}/submit` | Clearance or reporting |
| POST | `/api/v1/invoices/{id}/credit-note` | Credit note against the original |
| GET | `/invoices/{id}/xml` | Signed UBL document |
| GET | `/invoices/{id}/verify` | Signature verification report |
| GET | `/invoices/{id}/qr.png` | QR image |

## Layout

```
app/
  main.py            FastAPI app, routes, JSON API
  models.py          SQLAlchemy models (tenant-scoped, decimal strings)
  tenancy.py         Tenant context: filtered reads, guarded writes
  security.py        Password hashing, signed cookies, current user
  i18n.py            Arabic/English strings
  services/
    tax.py           VAT arithmetic and rounding rules
    ubl.py           UBL 2.1 builder
    hashing.py       Invoice hash, C14N, PIH chain
    signing.py       XAdES stamp, certificates, CSR
    qr.py            TLV payload encode/decode
    zatca_client.py  Simulator + real HTTP client, rule checks
    invoicing.py     Lifecycle: draft → issue → submit, notes, numbering
    fx.py            Rate capture
    audit.py         Append-only trail
  templates/         Jinja2, Arabic-first RTL
tests/               72 tests
scripts/seed.py      Believable Saudi sample data
docs/                Arabic explainer, screenshots
```

## What a real deployment adds

- A production CSID and the certificate ZATCA issues for the VAT number, stored
  in a KMS or HSM rather than on disk.
- ZATCA's own validator (or their SDK) in CI, so schema and Schematron errors
  surface before submission.
- A queue for submission so a gateway outage cannot block the invoice counter,
  and a 24-hour reporting watchdog for simplified invoices.
- Arabic PDF/A-3 rendering with the XML embedded, for the copy handed to the
  buyer.
- Role separation (issuer, approver, auditor) and SSO.

## Sources

- ZATCA, *Electronic Invoice XML Implementation Standard* v1.2, 2023-05-19.
- ZATCA, *Security Features Implementation Standards* v1.1 (QR TLV, XAdES
  profile, CSR subject fields).
- UBL 2.1 (OASIS), EN 16931 semantic model.
