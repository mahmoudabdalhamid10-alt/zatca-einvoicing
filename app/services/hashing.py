"""Invoice hashing and the previous-invoice-hash chain.

ZATCA XML Implementation Standard v1.2, BR-KSA-26: the invoice hash is produced
from the document with

  1. the <ext:UBLExtensions> block removed,
  2. the <cac:AdditionalDocumentReference> whose <cbc:ID> is "QR" removed,
  3. the <cac:Signature> block removed,
  4. the result canonicalised with C14N11,
  5. hashed with SHA-256,
  6. base64-encoded.

libxml2 (through lxml) exposes C14N 1.0 and C14N 2.0, not C14N 1.1. For a
document without xml:base or xml:id attributes the three produce byte-identical
output, which is the case for every invoice this system generates; the choice is
noted in the README rather than hidden.
"""
from __future__ import annotations

import base64
import copy
import hashlib

from lxml import etree

NS = {
    "ext": "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}

# BR-KSA-26: the first invoice in a chain uses this constant, which ZATCA
# documents as the base64 of the SHA-256 of the character "0".
PIH_FIRST = (
    "NWZlY2ViNjZmZmM4NmYzOGQ5NTI3ODZjNmQ2OTZjNzljMmRiYzIzOWRkNGU5MWI0NjcyOWQ3M2EyN2ZiNTdlOQ=="
)


def transformed_copy(root: etree._Element) -> etree._Element:
    work = copy.deepcopy(root)
    for node in work.xpath("//ext:UBLExtensions", namespaces=NS):
        node.getparent().remove(node)
    for node in work.xpath(
        "//cac:AdditionalDocumentReference[cbc:ID='QR']", namespaces=NS
    ):
        node.getparent().remove(node)
    for node in work.xpath("//cac:Signature", namespaces=NS):
        node.getparent().remove(node)
    return work


def canonicalize(element: etree._Element) -> bytes:
    return etree.tostring(element, method="c14n", exclusive=False, with_comments=False)


def canonical_bytes_for_hash(root: etree._Element) -> bytes:
    return canonicalize(transformed_copy(root))


def sha256_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


def invoice_hash(root: etree._Element) -> str:
    return sha256_b64(canonical_bytes_for_hash(root))


def invoice_hash_from_xml(xml_bytes: bytes) -> str:
    root = etree.fromstring(xml_bytes)
    return invoice_hash(root)


def chain_hash(previous: str | None) -> str:
    return previous or PIH_FIRST
