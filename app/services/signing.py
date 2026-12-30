"""Cryptographic stamp (XAdES B-B) and certificate handling.

Profile, from ZATCA's Security Features Implementation Standards v1.1:

* XAdES enveloped signature, level B-B, over the whole invoice except the QR
  element (section 2.3.3 and requirement 12).
* SHA-256 digests, ECDSA on P-256 (requirement 16).
* Two references: the invoice body (with the three XPath transforms plus
  C14N11) and the SignedProperties element.
* KeyInfo carries the signing certificate and any chain certificates.
* The signature sits inside ext:UBLExtensions with the UBL signature wrapper,
  SignatureInformation ID "urn:oasis:names:specification:ubl:signature:1" and
  ReferencedSignatureID "urn:oasis:names:specification:ubl:signature:Invoice"
  (BR-KSA-28 and BR-KSA-29).

In this demo the key pair and certificate are self-signed and generated locally.
A production deployment signs with the certificate ZATCA issues during
onboarding; nothing else in this module changes.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import pathlib
from dataclasses import dataclass

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.x509.oid import NameOID, ObjectIdentifier

from lxml import etree

from ..config import CERT_DIR
from . import hashing

DS = "http://www.w3.org/2000/09/xmldsig#"
XADES = "http://uri.etsi.org/01903/v1.3.2#"
SIG_AGG = "urn:oasis:names:specification:ubl:schema:xsd:SignatureAggregateComponents-2"
SIG_BASIC = "urn:oasis:names:specification:ubl:schema:xsd:SignatureBasicComponents-2"
SIG_COMMON = "urn:oasis:names:specification:ubl:schema:xsd:CommonSignatureComponents-2"

C14N11 = "http://www.w3.org/2006/12/xml-c14n11"
XPATH = "http://www.w3.org/TR/1999/REC-xpath-19991116"
SHA256_URI = "http://www.w3.org/2001/04/xmlenc#sha256"
ECDSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256"
SIGNED_PROPS_TYPE = "http://uri.etsi.org/01903#SignedProperties"

ORGANIZATION_IDENTIFIER = ObjectIdentifier("2.5.4.97")
BUSINESS_CATEGORY = ObjectIdentifier("2.5.4.15")
REGISTERED_ADDRESS = ObjectIdentifier("2.5.4.26")


@dataclass
class KeyMaterial:
    certificate: x509.Certificate
    private_key: ec.EllipticCurvePrivateKey

    @property
    def fingerprint(self) -> str:
        return self.certificate.fingerprint(hashes.SHA256()).hex()


@dataclass
class SignedDocument:
    xml: bytes
    signature_value: str
    public_key_b64: str
    stamp_signature_b64: str
    document_digest: str
    signed_properties_digest: str
    signing_time: str


def _der(tag: int, content: bytes) -> bytes:
    length = len(content)
    if length < 0x80:
        encoded_len = bytes([length])
    else:
        raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
        encoded_len = bytes([0x80 | len(raw)]) + raw
    return bytes([tag]) + encoded_len + content


def issuer_serial_v2(cert: x509.Certificate) -> str:
    """base64 of the DER IssuerSerial used by SigningCertificateV2."""
    name_der = cert.issuer.public_bytes()
    general_name = _der(0xA4, name_der)          # [4] EXPLICIT directoryName
    general_names = _der(0x30, general_name)     # GeneralNames
    serial = cert.serial_number.to_bytes((cert.serial_number.bit_length() + 7) // 8, "big")
    if serial[0] & 0x80:
        serial = b"\x00" + serial
    serial_int = _der(0x02, serial)              # CertificateSerialNumber
    return base64.b64encode(_der(0x30, general_names + serial_int)).decode()


def generate_key_material(
    *,
    common_name: str,
    organization: str,
    organizational_unit: str = "Riyadh Branch",
    vat_number: str = "",
    country: str = "SA",
) -> KeyMaterial:
    key = ec.generate_private_key(ec.SECP256R1())
    subject_attrs = [
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, organizational_unit),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization),
        x509.NameAttribute(NameOID.COUNTRY_NAME, country),
    ]
    if vat_number:
        subject_attrs.append(x509.NameAttribute(ORGANIZATION_IDENTIFIER, vat_number))
    subject = x509.Name(subject_attrs)
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=True,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return KeyMaterial(certificate=cert, private_key=key)


def save_key_material(material: KeyMaterial, slug: str, cert_dir: pathlib.Path | None = None) -> tuple[str, str]:
    cert_dir = cert_dir or CERT_DIR
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / f"{slug}-cert.pem"
    key_path = cert_dir / f"{slug}-key.pem"
    cert_path.write_bytes(
        material.certificate.public_bytes(serialization.Encoding.PEM)
    )
    key_bytes = material.private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    key_path.write_bytes(key_bytes)
    key_path.chmod(0o600)
    return str(cert_path), str(key_path)


def load_key_material(slug: str, cert_dir: pathlib.Path | None = None) -> KeyMaterial | None:
    cert_dir = cert_dir or CERT_DIR
    cert_path = cert_dir / f"{slug}-cert.pem"
    key_path = cert_dir / f"{slug}-key.pem"
    if not cert_path.exists() or not key_path.exists():
        return None
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    return KeyMaterial(certificate=cert, private_key=key)


def cert_summary(cert: x509.Certificate) -> dict:
    def _attr(name):
        found = cert.subject.get_attributes_for_oid(name)
        return found[0].value if found else ""

    return {
        "subject": cert.subject.rfc4514_string(),
        "common_name": _attr(NameOID.COMMON_NAME),
        "organization": _attr(NameOID.ORGANIZATION_NAME),
        "vat_number": _attr(ORGANIZATION_IDENTIFIER),
        "serial": format(cert.serial_number, "X"),
        "fingerprint_sha256": cert.fingerprint(hashes.SHA256()).hex(),
        "not_before": cert.not_valid_before_utc.isoformat(),
        "not_after": cert.not_valid_after_utc.isoformat(),
        "signature_algorithm": cert.signature_hash_algorithm.name if cert.signature_hash_algorithm else "",
        "public_key_curve": getattr(cert.public_key(), "curve", None).name if isinstance(cert.public_key(), ec.EllipticCurvePublicKey) else "",
    }


def _xades_signature_element() -> etree._Element:
    nsmap = {"ds": DS, "xades": XADES}
    sig = etree.Element(f"{{{DS}}}Signature", nsmap=nsmap, Id="signature")
    signed_info = etree.SubElement(sig, f"{{{DS}}}SignedInfo")
    etree.SubElement(signed_info, f"{{{DS}}}CanonicalizationMethod", Algorithm=C14N11)
    etree.SubElement(signed_info, f"{{{DS}}}SignatureMethod", Algorithm=ECDSA_SHA256)

    ref1 = etree.SubElement(signed_info, f"{{{DS}}}Reference", Id="Reference-ID-1", URI="")
    transforms = etree.SubElement(ref1, f"{{{DS}}}Transforms")
    for xpath in (
        "not(//ancestor-or-self::ext:UBLExtensions)",
        "not(//ancestor-or-self::cac:Signature)",
        "not(//ancestor-or-self::cac:AdditionalDocumentReference[cbc:ID='QR'])",
    ):
        transform = etree.SubElement(transforms, f"{{{DS}}}Transform", Algorithm=XPATH)
        etree.SubElement(transform, f"{{{DS}}}XPath").text = xpath
    etree.SubElement(transforms, f"{{{DS}}}Transform", Algorithm=C14N11)
    etree.SubElement(ref1, f"{{{DS}}}DigestMethod", Algorithm=SHA256_URI)
    etree.SubElement(ref1, f"{{{DS}}}DigestValue")

    ref2 = etree.SubElement(
        signed_info, f"{{{DS}}}Reference", Id="Reference-ID-2",
        URI="#xadesSignedProperties", Type=SIGNED_PROPS_TYPE,
    )
    etree.SubElement(ref2, f"{{{DS}}}DigestMethod", Algorithm=SHA256_URI)
    etree.SubElement(ref2, f"{{{DS}}}DigestValue")

    etree.SubElement(sig, f"{{{DS}}}SignatureValue")
    key_info = etree.SubElement(sig, f"{{{DS}}}KeyInfo")
    x509_data = etree.SubElement(key_info, f"{{{DS}}}X509Data")
    etree.SubElement(x509_data, f"{{{DS}}}X509Certificate")
    return sig


def _fill_signed_properties(sig: etree._Element, cert: x509.Certificate, signing_time: str) -> etree._Element:
    obj = etree.SubElement(sig, f"{{{DS}}}Object")
    qualifying = etree.SubElement(obj, f"{{{XADES}}}QualifyingProperties", Target="#signature")
    props = etree.SubElement(
        qualifying, f"{{{XADES}}}SignedProperties", Id="xadesSignedProperties"
    )
    sig_props = etree.SubElement(props, f"{{{XADES}}}SignedSignatureProperties")
    etree.SubElement(sig_props, f"{{{XADES}}}SigningTime").text = signing_time

    signing_cert = etree.SubElement(sig_props, f"{{{XADES}}}SigningCertificateV2")
    cert_node = etree.SubElement(signing_cert, f"{{{XADES}}}Cert")
    digest_node = etree.SubElement(cert_node, f"{{{XADES}}}CertDigest")
    etree.SubElement(digest_node, f"{{{DS}}}DigestMethod", Algorithm=SHA256_URI)
    etree.SubElement(digest_node, f"{{{DS}}}DigestValue").text = base64.b64encode(
        hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).digest()
    ).decode()
    etree.SubElement(cert_node, f"{{{XADES}}}IssuerSerialV2").text = issuer_serial_v2(cert)

    policy = etree.SubElement(sig_props, f"{{{XADES}}}SignaturePolicyIdentifier")
    policy_id = etree.SubElement(policy, f"{{{XADES}}}SignaturePolicyId")
    sig_policy_id = etree.SubElement(policy_id, f"{{{XADES}}}SigPolicyId")
    etree.SubElement(sig_policy_id, f"{{{XADES}}}Identifier").text = (
        "urn:oasis:names:specification:ubl:dsig:enveloped:xades"
    )

    data_props = etree.SubElement(props, f"{{{XADES}}}SignedDataObjectProperties")
    fmt = etree.SubElement(
        data_props, f"{{{XADES}}}DataObjectFormat", ObjectReference="#Reference-ID-1"
    )
    etree.SubElement(fmt, f"{{{XADES}}}MimeType").text = "text/xml"
    return props


def sign_document(xml_bytes: bytes, material: KeyMaterial, *, signing_time: dt.datetime | None = None) -> SignedDocument:
    root = etree.fromstring(xml_bytes)
    ext = root.find(f"{{{hashing.NS['ext']}}}UBLExtensions")
    if ext is None:
        raise ValueError("Invoice XML has no ext:UBLExtensions block to hold the stamp")

    signing_dt = signing_time or dt.datetime.now(dt.timezone.utc)
    signing_time_text = signing_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Wrapper required by BR-KSA-28/29.
    for child in list(ext):
        ext.remove(child)
    ubl_ext = etree.SubElement(ext, f"{{{hashing.NS['ext']}}}UBLExtension")
    etree.SubElement(ubl_ext, f"{{{hashing.NS['ext']}}}ExtensionURI").text = (
        "urn:oasis:names:specification:ubl:dsig:enveloped:xades"
    )
    content = etree.SubElement(ubl_ext, f"{{{hashing.NS['ext']}}}ExtensionContent")
    doc_signatures = etree.SubElement(
        content, f"{{{SIG_COMMON}}}UBLDocumentSignatures",
        nsmap={"sig": SIG_COMMON, "sac": SIG_AGG, "sbc": SIG_BASIC},
    )
    info = etree.SubElement(doc_signatures, f"{{{SIG_AGG}}}SignatureInformation")
    etree.SubElement(info, f"{{{hashing.NS['cbc']}}}ID").text = (
        "urn:oasis:names:specification:ubl:signature:1"
    )
    etree.SubElement(info, f"{{{SIG_BASIC}}}ReferencedSignatureID").text = (
        "urn:oasis:names:specification:ubl:signature:Invoice"
    )

    sig = _xades_signature_element()
    info.append(sig)

    # Reference 1: the invoice body, transformed exactly as hashing.py does.
    doc_digest = hashing.invoice_hash(root)
    refs = sig.findall(f"{{{DS}}}SignedInfo/{{{DS}}}Reference")
    refs[0].find(f"{{{DS}}}DigestValue").text = doc_digest

    # Reference 2: SignedProperties.
    props = _fill_signed_properties(sig, material.certificate, signing_time_text)
    props_digest = base64.b64encode(
        hashlib.sha256(hashing.canonicalize(props)).digest()
    ).decode()
    refs[1].find(f"{{{DS}}}DigestValue").text = props_digest

    # SignatureValue over the canonical SignedInfo.
    signed_info = sig.find(f"{{{DS}}}SignedInfo")
    to_sign = hashing.canonicalize(signed_info)
    der_signature = material.private_key.sign(to_sign, ec.ECDSA(hashes.SHA256()))
    signature_value = base64.b64encode(der_signature).decode()
    sig.find(f"{{{DS}}}SignatureValue").text = signature_value

    sig.find(f"{{{DS}}}KeyInfo/{{{DS}}}X509Data/{{{DS}}}X509Certificate").text = base64.b64encode(
        material.certificate.public_bytes(serialization.Encoding.DER)
    ).decode()

    public_key_b64 = base64.b64encode(
        material.certificate.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    ).decode()

    out = etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=False)
    return SignedDocument(
        xml=out,
        signature_value=signature_value,
        public_key_b64=public_key_b64,
        stamp_signature_b64=base64.b64encode(material.certificate.signature).decode(),
        document_digest=doc_digest,
        signed_properties_digest=props_digest,
        signing_time=signing_time_text,
    )


def sign_hash(hash_b64: str, material: KeyMaterial) -> str:
    """ECDSA signature over the invoice hash, for QR tag 7."""
    digest = base64.b64decode(hash_b64)
    der = material.private_key.sign(
        digest, ec.ECDSA(asym_utils.Prehashed(hashes.SHA256()))
    )
    return base64.b64encode(der).decode()


def verify_document(xml_bytes: bytes) -> dict:
    """Re-check the stamp end to end: both digests and the ECDSA signature."""
    root = etree.fromstring(xml_bytes)
    sig = root.find(f".//{{{DS}}}Signature")
    report = {
        "signature_present": sig is not None,
        "document_digest_ok": False,
        "signed_properties_digest_ok": False,
        "signature_ok": False,
        "valid": False,
        "certificate": None,
        "signing_time": None,
        "algorithm": "ECDSA P-256 / SHA-256",
        "errors": [],
    }
    if sig is None:
        report["errors"].append("No ds:Signature element found")
        return report

    refs = sig.findall(f"{{{DS}}}SignedInfo/{{{DS}}}Reference")
    if len(refs) < 2:
        report["errors"].append("SignedInfo has fewer than two references")
        return report

    recomputed = hashing.invoice_hash(root)
    stored = refs[0].find(f"{{{DS}}}DigestValue").text
    report["document_digest_ok"] = recomputed == stored
    if not report["document_digest_ok"]:
        report["errors"].append("Invoice digest does not match the document body")

    props = sig.find(f".//{{{XADES}}}SignedProperties")
    if props is not None:
        props_digest = base64.b64encode(
            hashlib.sha256(hashing.canonicalize(props)).digest()
        ).decode()
        stored_props = refs[1].find(f"{{{DS}}}DigestValue").text
        report["signed_properties_digest_ok"] = props_digest == stored_props
        if not report["signed_properties_digest_ok"]:
            report["errors"].append("SignedProperties digest mismatch")
        signing_time = props.find(f".//{{{XADES}}}SigningTime")
        report["signing_time"] = signing_time.text if signing_time is not None else None

    cert_b64 = sig.find(f"{{{DS}}}KeyInfo/{{{DS}}}X509Data/{{{DS}}}X509Certificate")
    if cert_b64 is None or not cert_b64.text:
        report["errors"].append("KeyInfo carries no certificate")
        return report
    cert = x509.load_der_x509_certificate(base64.b64decode(cert_b64.text))
    report["certificate"] = cert_summary(cert)

    signed_info = sig.find(f"{{{DS}}}SignedInfo")
    signature_value = sig.find(f"{{{DS}}}SignatureValue").text
    try:
        cert.public_key().verify(
            base64.b64decode(signature_value),
            hashing.canonicalize(signed_info),
            ec.ECDSA(hashes.SHA256()),
        )
        report["signature_ok"] = True
    except Exception as exc:  # noqa: BLE001 - report, never raise to the caller
        report["errors"].append(f"Signature verification failed: {exc}")
    # A document is only valid when the stamp covers what is actually there:
    # the ECDSA value can verify while a tampered body no longer matches its
    # digest, which is exactly the case a verifier must reject.
    report["valid"] = bool(
        report["signature_ok"] and report["document_digest_ok"]
        and report["signed_properties_digest_ok"]
    )
    if not report["valid"] and not report["errors"]:
        report["errors"].append("The stamp does not cover the current document content")
    return report


def build_csr(
    material: KeyMaterial,
    *,
    common_name: str,
    organization: str,
    organizational_unit: str,
    vat_number: str,
    address: str,
    invoice_type_flags: str = "1100",
) -> str:
    """PKCS#10 CSR in the ZATCA subject profile (Security Features v1.1, Table 1)."""
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            x509.NameAttribute(ORGANIZATION_IDENTIFIER, vat_number),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, organizational_unit),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization),
            x509.NameAttribute(NameOID.COUNTRY_NAME, "SA"),
        ]
    )
    san_dir = x509.DirectoryName(
        x509.Name(
            [
                x509.NameAttribute(BUSINESS_CATEGORY, invoice_type_flags),
                x509.NameAttribute(REGISTERED_ADDRESS, address),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization),
                x509.NameAttribute(NameOID.COUNTRY_NAME, "SA"),
            ]
        )
    )
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(subject)
        .add_extension(x509.SubjectAlternativeName([san_dir]), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(material.private_key, hashes.SHA256())
    )
    return base64.b64encode(csr.public_bytes(serialization.Encoding.DER)).decode()
