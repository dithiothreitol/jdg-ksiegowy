"""Podpisy UPO z lokalnym certyfikatem testowym, bez połączenia z MF."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree
from signxml import XMLSigner
from signxml.xades import XAdESSigner

from jdg_ksiegowy.app import jpk
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.mf_gateway.upo import verify_receipt
from jdg_ksiegowy.registry.repository import FilingRepository


def _identity():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic UPO")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.PEM)


@pytest.fixture(scope="module")
def identity():
    return _identity()


@pytest.fixture
def signed(tmp_path, monkeypatch, identity):
    key, pem = identity
    pin = tmp_path / "signer.pem"
    pin.write_bytes(pem)
    monkeypatch.setattr(settings.mf, "upo_cert_test", str(pin))
    path = tmp_path / "upo.xml"

    def create(body="<NumerReferencyjny>REF1</NumerReferencyjny>", signer=XMLSigner, **kwargs):
        root = etree.fromstring(f'<UPO xmlns="urn:synthetic">{body}</UPO>'.encode())
        signature = signer().sign(root, key=key, cert=pem, **kwargs)
        path.write_bytes(etree.tostring(signature))
        return str(path)

    return create


@pytest.mark.parametrize("signer", [XMLSigner, XAdESSigner])
def test_signed_reference_and_environment(signed, signer, monkeypatch):
    path = signed(signer=signer)
    assert verify_receipt(path, "test", "REF1") == "signed_reference_match"
    assert verify_receipt(path, "test", "OTHER") == "signed_reference_mismatch"
    assert verify_receipt(path, "prod", "REF1") == "not_configured"
    monkeypatch.setattr(settings.mf, "upo_cert_prod", path + ".missing")
    assert verify_receipt(path, "prod", "REF1") == "certificate_error"


def test_embedded_certificate_is_not_a_trust_source(signed):
    path = signed()
    _, other_pem = _identity()
    Path(settings.mf.upo_cert_test).write_bytes(other_pem)
    assert verify_receipt(path, "test", "REF1") == "signature_unverified"


@pytest.mark.parametrize(
    "body",
    [
        "<Other>REF1</Other>",
        "<NumerReferencyjny>REF1</NumerReferencyjny><ReferenceNumber>REF2</ReferenceNumber>",
    ],
)
def test_missing_or_ambiguous_reference_is_unavailable(signed, body):
    assert verify_receipt(signed(body), "test", "REF1") == "signed_reference_unavailable"


def test_signature_on_only_one_element_is_insufficient(signed):
    path = signed('<NumerReferencyjny Id="part">REF1</NumerReferencyjny>', reference_uri="#part")
    assert verify_receipt(path, "test", "REF1") == "signature_unverified"


def test_status_rechecks_local_receipt_without_changing_acceptance(signed, isolated_db, tmp_path):
    path = Path(signed())
    repo = FilingRepository()
    filing = repo.create(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        file_path=str(tmp_path / "jpk.xml"),
        sha256="synthetic",
        env="test",
    )
    repo.update(
        filing.id, status="accepted", status_code=200, reference_number="REF1", upo_path=str(path)
    )
    assert jpk.status(reference="REF1")[0].upo_verification == "signed_reference_match"
    path.write_bytes(path.read_bytes().replace(b"REF1", b"REF2"))
    changed = jpk.status(reference="REF1")[0]
    assert changed.upo_verification == "signature_unverified"
    assert changed.status == "accepted" and changed.status_code == 200
    path.write_bytes(b"<UPO/>")
    assert jpk.status(reference="REF1")[0].upo_verification == "signature_unverified"
