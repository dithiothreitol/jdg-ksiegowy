"""Kontrola XMLDSig UPO przypiętym kluczem. Nie ocenia ważności prawnej XAdES."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from lxml import etree
from signxml import SignatureConfiguration, XMLVerifier
from signxml.exceptions import SignXMLException

from jdg_ksiegowy.config import settings

UpoVerification = Literal[
    "missing",
    "not_configured",
    "certificate_error",
    "signature_unverified",
    "signed_reference_unavailable",
    "signed_reference_mismatch",
    "signed_reference_match",
]

_DS = "{http://www.w3.org/2000/09/xmldsig#}"


def _verified_root(data: bytes, cert: x509.Certificate) -> etree._Element:
    """Obsługujemy jeden podpis obejmujący cały dokument, także z dodatkowymi referencjami."""
    root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True))
    signatures = root.findall(f".//{_DS}Signature")
    if root.getroottree().docinfo.doctype or len(signatures) != 1:
        raise ValueError("Nieobsługiwany dokument UPO.")
    signature = signatures[0]
    if signature.getparent() is not root:
        raise ValueError("Nieobsługiwane położenie podpisu.")
    refs = signature.findall(f"{_DS}SignedInfo/{_DS}Reference")
    allowed = {""}
    if root.get("Id"):
        allowed.add(f"#{root.get('Id')}")
    whole = [i for i, ref in enumerate(refs) if ref.get("URI") in allowed]
    if len(whole) != 1:
        raise ValueError("Brak jednoznacznego podpisu całego dokumentu.")
    results = XMLVerifier().verify(
        root,
        x509_cert=cert,
        expect_config=SignatureConfiguration(location="./", expect_references=len(refs)),
    )
    result = results[whole[0]] if isinstance(results, list) else results
    expected_key = cert.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    if result.signature_key != expected_key:
        raise ValueError("Podpis pochodzi z innego klucza.")
    signed = result.signed_xml
    if signed is None or signed.tag != root.tag:
        raise ValueError("Podpis nie obejmuje dokumentu UPO.")
    return signed


def verify_receipt(path: str | None, env: str, reference: str | None) -> UpoVerification:
    """Sprawdź aktualne bajty i wyłącznie referencję z podpisanej części XML."""
    if not path or not Path(path).is_file():
        return "missing"
    pin = {"test": settings.mf.upo_cert_test, "prod": settings.mf.upo_cert_prod}.get(env)
    if not pin:
        return "not_configured"
    try:
        (cert,) = x509.load_pem_x509_certificates(Path(pin).expanduser().read_bytes())
        if not cert.not_valid_before_utc <= datetime.now(UTC) <= cert.not_valid_after_utc:
            return "certificate_error"
    except (OSError, ValueError, RuntimeError, UnsupportedAlgorithm):
        return "certificate_error"
    try:
        signed = _verified_root(Path(path).read_bytes(), cert)
    except (
        OSError,
        SignXMLException,
        etree.LxmlError,
        UnsupportedAlgorithm,
        ValueError,
        TypeError,
    ):
        return "signature_unverified"

    fields = signed.xpath(
        "descendant::*[local-name()='NumerReferencyjny' or local-name()='ReferenceNumber']"
    )
    if not reference or len(fields) != 1 or len(fields[0]) or not fields[0].text:
        return "signed_reference_unavailable"
    if fields[0].text.strip() != reference:
        return "signed_reference_mismatch"
    return "signed_reference_match"
