"""QR TLV payload, per ZATCA Security Features v1.1 section 4."""
import base64
import hashlib

from app.services import qr


def payload(**overrides):
    values = dict(
        seller_name="شركة الندى للتجارة", vat_number="310123456700003",
        timestamp="2026-12-30T09:15:00Z", total_with_vat="1150.00", vat_total="150.00",
    )
    values.update(overrides)
    return qr.build_payload(**values)


def test_first_five_tags_decode_to_the_invoice_values():
    decoded = qr.decode_payload(payload())
    assert decoded[1] == "شركة الندى للتجارة"
    assert decoded[2] == "310123456700003"
    assert decoded[3] == "2026-12-30T09:15:00Z"
    assert decoded[4] == "1150.00"
    assert decoded[5] == "150.00"


def test_tlv_length_is_the_utf8_byte_length_not_the_character_count():
    raw = base64.b64decode(payload())
    assert raw[0] == 1
    assert raw[1] == len("شركة الندى للتجارة".encode("utf-8"))
    assert raw[1] > len("شركة الندى للتجارة")


def test_hash_tag_is_the_raw_32_byte_digest():
    digest = hashlib.sha256(b"invoice").digest()
    encoded = base64.b64encode(digest).decode()
    raw = base64.b64decode(payload(invoice_hash_b64=encoded))
    i = 0
    fields = {}
    while i < len(raw):
        tag, length = raw[i], raw[i + 1]
        fields[tag] = raw[i + 2:i + 2 + length]
        i += 2 + length
    assert len(fields[6]) == 32
    assert fields[6] == digest


def test_signed_fields_are_appended_in_order():
    decoded = qr.decode_payload(payload(
        invoice_hash_b64=base64.b64encode(b"x" * 32).decode(),
        signature_b64="SIG", public_key_b64="PUB", stamp_signature_b64="STAMP",
    ))
    assert list(decoded) == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert decoded[7] == "SIG" and decoded[8] == "PUB" and decoded[9] == "STAMP"


def test_payload_stays_under_the_700_character_limit():
    full = payload(
        invoice_hash_b64=base64.b64encode(b"x" * 32).decode(),
        signature_b64="M" * 96, public_key_b64="M" * 120, stamp_signature_b64="M" * 96,
    )
    assert len(full) < 700


def test_amounts_are_rounded_to_two_decimals_in_the_payload():
    decoded = qr.decode_payload(payload(total_with_vat="1150.005", vat_total="150.004"))
    assert decoded[4] == "1150.01"
    assert decoded[5] == "150.00"
