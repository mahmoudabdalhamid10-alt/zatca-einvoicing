"""ZATCA QR code payload (TLV, base64).

Field definitions: ZATCA Security Features Implementation Standards v1.1,
section 4 and Table 3.

    tag 1  seller name
    tag 2  seller VAT registration number
    tag 3  invoice timestamp, ISO 8601 (e.g. 2026-12-30T11:05:00Z)
    tag 4  invoice total with VAT
    tag 5  VAT total
    tag 6  invoice hash: raw 32-byte SHA-256 digest (length is always 32)
    tag 7  ECDSA signature over the invoice hash
    tag 8  ECDSA public key of the signing certificate
    tag 9  ECDSA signature of the cryptographic stamp issued by ZATCA's CA

Tags 1-5 are mandatory in every phase; 6-9 belong to the integration phase and
are added once the invoice is stamped. Values are UTF-8 and the length byte is
the length of the UTF-8 encoding.
"""
from __future__ import annotations

import base64
from typing import Iterable

from ..money import round2


def _tlv(tag: int, value: bytes) -> bytes:
    if len(value) > 255:
        raise ValueError(f"QR TLV field {tag} is longer than 255 bytes")
    return bytes([tag, len(value)]) + value


def build_payload(
    *,
    seller_name: str,
    vat_number: str,
    timestamp: str,
    total_with_vat,
    vat_total,
    invoice_hash_b64: str | None = None,
    signature_b64: str | None = None,
    public_key_b64: str | None = None,
    stamp_signature_b64: str | None = None,
) -> str:
    fields: list[tuple[int, bytes]] = [
        (1, seller_name.encode("utf-8")),
        (2, vat_number.encode("utf-8")),
        (3, timestamp.encode("utf-8")),
        (4, str(round2(total_with_vat)).encode("utf-8")),
        (5, str(round2(vat_total)).encode("utf-8")),
    ]
    if invoice_hash_b64:
        fields.append((6, base64.b64decode(invoice_hash_b64)))  # raw digest, 32 bytes
    if signature_b64:
        fields.append((7, signature_b64.encode("utf-8")))
    if public_key_b64:
        fields.append((8, public_key_b64.encode("utf-8")))
    if stamp_signature_b64:
        fields.append((9, stamp_signature_b64.encode("utf-8")))
    return base64.b64encode(b"".join(_tlv(t, v) for t, v in fields)).decode("ascii")


def decode_payload(payload: str) -> dict[int, str]:
    """Decode a TLV payload back into readable fields (used by tests and the UI)."""
    raw = base64.b64decode(payload)
    out: dict[int, str] = {}
    i = 0
    while i < len(raw):
        tag = raw[i]
        length = raw[i + 1]
        value = raw[i + 2 : i + 2 + length]
        if tag == 6:
            out[tag] = base64.b64encode(value).decode("ascii")
        else:
            out[tag] = value.decode("utf-8", errors="replace")
        i += 2 + length
    return out


def tags(payload: str) -> Iterable[int]:
    return decode_payload(payload).keys()
