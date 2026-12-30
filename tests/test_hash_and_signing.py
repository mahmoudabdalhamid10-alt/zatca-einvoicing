"""Invoice hash, hash chain and the XAdES cryptographic stamp."""
from decimal import Decimal as D

import pytest
from lxml import etree

from app.services import hashing, signing, tax, ubl


def signed_document(**overrides):
    totals = tax.calculate([tax.LineInput(description_ar="بند", quantity=D("1"), unit_price=D("1000.00"))])
    doc = ubl.UblDocument(
        number="INV-2026-0001", uuid="11111111-2222-3333-4444-555555555555", icv=1,
        seller=ubl.Party(name_ar="شركة الندى", vat_number="310123456700003", crn="1010123456",
                         street="طريق الملك فهد", building="7453", district="العليا",
                         city="الرياض", postal_code="12244"),
        buyer=ubl.Party(name_ar="عميل", vat_number="311234567800003", building="2211",
                        street="شارع", city="الرياض", postal_code="11432"),
        previous_hash=hashing.PIH_FIRST, qr_payload="QRDATA",
    )
    doc.lines = [ubl.UblLine(id=1, name="بند", quantity=D("1"), unit_code="PCE",
                             line_extension=totals.line_extension_total,
                             vat_amount=D("150.00"), tax_category="S", tax_rate=D("0.15"),
                             unit_price=D("1000.00"))]
    doc.tax_subtotals = [ubl.UblTaxSubtotal("S", D("0.15"), totals.tax_exclusive_total, D("150.00"))]
    doc.line_extension_total = totals.line_extension_total
    doc.tax_exclusive_total = totals.tax_exclusive_total
    doc.tax_amount_total = totals.tax_amount_total
    doc.tax_inclusive_total = totals.tax_inclusive_total
    doc.payable_total = totals.payable_total
    for k, v in overrides.items():
        setattr(doc, k, v)
    return ubl.build(doc)


@pytest.fixture(scope="module")
def material():
    return signing.generate_key_material(
        common_name="test-EGS-01", organization="Al Nada Trading Co.",
        vat_number="310123456700003",
    )


def test_hash_is_stable_and_matches_a_recomputation(material):
    xml = signed_document()
    first = hashing.invoice_hash_from_xml(xml)
    second = hashing.invoice_hash_from_xml(xml)
    assert first == second
    signed = signing.sign_document(xml, material)
    assert hashing.invoice_hash_from_xml(signed.xml) == signed.document_digest == first


def test_hash_ignores_the_qr_value_and_the_signature():
    xml = signed_document()
    baseline = hashing.invoice_hash_from_xml(xml)
    changed = signed_document(qr_payload="A-DIFFERENT-QR")
    assert hashing.invoice_hash_from_xml(changed) == baseline


def test_hash_changes_when_the_body_changes():
    baseline = hashing.invoice_hash_from_xml(signed_document())
    changed = hashing.invoice_hash_from_xml(signed_document(number="INV-2026-0002"))
    assert changed != baseline


def test_hash_is_base64_of_a_sha256_digest():
    import base64
    value = hashing.invoice_hash_from_xml(signed_document())
    assert len(base64.b64decode(value)) == 32


def test_first_invoice_uses_the_zatca_constant():
    assert hashing.PIH_FIRST.startswith("NWZlY2ViNjZmZmM4NmYzOGQ5NTI3ODZj")
    assert hashing.chain_hash(None) == hashing.PIH_FIRST
    assert hashing.chain_hash("abc") == "abc"


def test_signature_verifies_end_to_end(material):
    signed = signing.sign_document(signed_document(), material)
    report = signing.verify_document(signed.xml)
    assert report["signature_present"]
    assert report["document_digest_ok"]
    assert report["signed_properties_digest_ok"]
    assert report["signature_ok"]
    assert report["valid"] is True
    assert report["certificate"]["signature_algorithm"] == "sha256"
    assert report["certificate"]["public_key_curve"] == "secp256r1"


def test_tampering_with_an_amount_breaks_verification(material):
    signed = signing.sign_document(signed_document(), material)
    root = etree.fromstring(signed.xml)
    node = root.find(".//{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PayableAmount")
    node.text = "1.00"
    tampered = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
    report = signing.verify_document(tampered)
    # The ECDSA value still verifies over SignedInfo, but the body no longer
    # matches its digest, so the document as a whole must be rejected.
    assert report["document_digest_ok"] is False
    assert report["valid"] is False


def test_xades_wrapper_uses_the_ids_zatca_requires(material):
    signed = signing.sign_document(signed_document(), material)
    root = etree.fromstring(signed.xml)
    ns = {"ext": hashing.NS["ext"], "cac": hashing.NS["cac"], "cbc": hashing.NS["cbc"],
          "ds": signing.DS, "xades": signing.XADES,
          "sac": signing.SIG_AGG, "sbc": signing.SIG_BASIC}
    assert root.findtext("ext:UBLExtensions/ext:UBLExtension/ext:ExtensionURI", namespaces=ns) == \
        "urn:oasis:names:specification:ubl:dsig:enveloped:xades"
    assert root.findtext(".//sac:SignatureInformation/cbc:ID", namespaces=ns) == \
        "urn:oasis:names:specification:ubl:signature:1"
    assert root.findtext(".//sac:SignatureInformation/sbc:ReferencedSignatureID", namespaces=ns) == \
        "urn:oasis:names:specification:ubl:signature:Invoice"
    refs = root.findall(".//ds:SignedInfo/ds:Reference", namespaces=ns)
    assert len(refs) == 2
    assert refs[0].get("URI") == ""
    assert refs[1].get("Type") == "http://uri.etsi.org/01903#SignedProperties"
    transforms = [t.get("Algorithm") for t in refs[0].findall("ds:Transforms/ds:Transform", namespaces=ns)]
    assert transforms[-1] == "http://www.w3.org/2006/12/xml-c14n11"
    assert root.find(".//xades:SignedProperties", namespaces=ns).get("Id") == "xadesSignedProperties"
    assert root.find(".//xades:SigningCertificateV2", namespaces=ns) is not None
    assert root.find(".//ds:Signature", namespaces=ns).get("Id") == "signature"


def test_ecdsa_signature_is_not_rsa(material):
    signed = signing.sign_document(signed_document(), material)
    root = etree.fromstring(signed.xml)
    algorithm = root.find(".//{http://www.w3.org/2000/09/xmldsig#}SignatureMethod").get("Algorithm")
    assert algorithm == "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256"


def test_csr_carries_the_zatca_subject_profile(material):
    import base64
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    csr_b64 = signing.build_csr(
        material, common_name="alnada-EGS-01", organization="Al Nada Trading Co.",
        organizational_unit="Riyadh Branch", vat_number="310123456700003",
        address="7453 King Fahd Road, Riyadh",
    )
    csr = x509.load_der_x509_csr(base64.b64decode(csr_b64))
    assert csr.is_signature_valid
    assert csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "alnada-EGS-01"
    assert csr.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)[0].value == "Al Nada Trading Co."
    assert csr.subject.get_attributes_for_oid(NameOID.COUNTRY_NAME)[0].value == "SA"
