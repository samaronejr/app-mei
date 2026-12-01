"""22-05 ii(b): certificate and key files never reach storage (gap 5, ruling R3).

A certificate/key suffix alone refuses the file. So does, without a suffix, a PEM
certificate/key boundary anywhere in the bytes, a DER X.509 certificate, a DER or BER
PKCS#12/PFX or a PKCS#8 key, each recognized structurally and proved at the storage
call itself. A signed fiscal XML, which carries its public certificate, still imports;
another ordinary unaccepted file keeps the retained-refusal policy. The fixtures are
inert structures built here: no real certificate or key is generated or stored.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake, IntakeState
from tests.integrations.capture_fixtures import xml
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world
from tests.integrations.ciencia_import_support import (
    NOTHING_REGISTERED,
    NOTHING_STORED,
    delta,
    journal,
    observed,
    post,
    quarantined,
)

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)
CREDENTIAL = (
    "Arquivos de certificado digital ou de chave privada não são aceitos nesta"
    " importação." + NOTHING_STORED
)
REFUSED_TYPE = (
    "O arquivo não é um XML aceito e ficou retido de forma privada."
    + NOTHING_REGISTERED
)


def _tlv(tag: int, body: bytes) -> bytes:
    size = len(body)
    if size < 0x80:
        return bytes([tag, size]) + body
    raw = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(raw)]) + raw + body


def _seq(*parts: bytes) -> bytes:
    return _tlv(0x30, b"".join(parts))


def _int(value: int) -> bytes:
    return _tlv(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def _oid(hex_body: str) -> bytes:
    return _tlv(0x06, bytes.fromhex(hex_body))


def _ber(tag: int, *parts: bytes) -> bytes:
    return bytes([tag, 0x80]) + b"".join(parts) + bytes(2)


NULL = b"\x05\x00"
RSA = _seq(_oid("2a864886f70d010101"), NULL)  # rsaEncryption
SIGNED_WITH = _seq(_oid("2a864886f70d01010b"), NULL)  # sha256WithRSAEncryption
NAME = _seq(_tlv(0x31, _seq(_oid("550403"), _tlv(0x0C, b"inert fixture"))))
WINDOW = _seq(_tlv(0x17, b"260101000000Z"), _tlv(0x17, b"270101000000Z"))
# RFC 5280 4.1: Certificate ::= SEQUENCE { tbsCertificate, signatureAlgorithm, sig }.
CERTIFICATE = _seq(
    _seq(
        _tlv(0xA0, _int(2)),
        _int(7),
        SIGNED_WITH,
        NAME,
        WINDOW,
        NAME,
        _seq(RSA, _tlv(0x03, b"\x00" + _seq(_int(3), _int(65537)))),
    ),
    SIGNED_WITH,
    _tlv(0x03, b"\x00" + bytes(16)),
)
# RFC 7292 4: PFX ::= SEQUENCE { version 3, authSafe ContentInfo(data), macData }.
PFX = _seq(
    _int(3),
    _seq(_oid("2a864886f70d010701"), _tlv(0xA0, _tlv(0x04, _seq()))),
    _seq(_seq(SIGNED_WITH, _tlv(0x04, bytes(32))), _tlv(0x04, bytes(8)), _int(2048)),
)
# RFC 7292 allows BER: NSS's pk12util writes the PFX with indefinite lengths.
BER_PFX = _ber(
    0x30, _int(3), _ber(0x30, _oid("2a864886f70d010701"), _ber(0xA0, _seq()))
)
# RFC 5208 5: PrivateKeyInfo ::= SEQUENCE { version 0, algorithm, privateKey }.
PRIVATE_KEY = _seq(_int(0), RSA, _tlv(0x04, _seq(_int(0), _int(3), _int(65537))))
# RFC 5208 6: EncryptedPrivateKeyInfo ::= SEQUENCE { algorithm, encryptedData }.
ENCRYPTED_KEY = _seq(_seq(_oid("2a864886f70d01050d"), _seq()), _tlv(0x04, bytes(24)))
# A bare SEQUENCE of two integers: no certificate or key structure at all.
NOT_A_CREDENTIAL = _seq(_int(0), _int(1))


def _pem(label: str, der: bytes) -> bytes:
    body = base64.encodebytes(der).decode().strip()
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n".encode()


# RFC 7468 2: explanatory text may precede a boundary (OpenSSL pkcs12, x509 -text).
BAG = b"Bag Attributes\n    localKeyID: 01 02 03 04\nKey Attributes: <No Attributes>\n"
DUMP = b"Certificate:\n    Data:\n        Version: 3 (0x2)\n"
PEM_KEY = _pem("PRIVATE KEY", PRIVATE_KEY)
NAMED = [
    "nota.pfx",
    "nota.P12",
    "NOTA.PEM",
    "nota.key",
    "nota.cer",
    "nota.crt",
    "nota.der",
]
RENAMED = {
    "pem-certificate": _pem("CERTIFICATE", CERTIFICATE),
    "pem-private-key": _pem("PRIVATE KEY", PRIVATE_KEY),
    "pem-rsa-key-after-blank-lines": b"\n\n" + _pem("RSA PRIVATE KEY", PRIVATE_KEY),
    "der-x509": CERTIFICATE,
    "pkcs12": PFX,
    "pkcs8-der": PRIVATE_KEY,
    "pkcs8-encrypted-der": ENCRYPTED_KEY,
    "pem-key-after-bag-attributes": BAG + PEM_KEY,
    "pem-certificate-after-text-dump": DUMP + _pem("CERTIFICATE", CERTIFICATE),
    "pem-encrypted-key-after-comment": b"# exportada\n"
    + _pem("ENCRYPTED PRIVATE KEY", ENCRYPTED_KEY),
    "pem-key-crlf-indented": (BAG + PEM_KEY).replace(b"\n", b"\r\n  "),
    "pem-key-cr-lines": (BAG + PEM_KEY).replace(b"\n", b"\r"),
    # A boundary inside a line: a JSON string, an XML comment or a CDATA section.
    "pem-key-in-json": b'{"chave": "' + PEM_KEY.replace(b"\n", b"\\n") + b'"}',
    "pem-key-in-an-xml-comment": b"<nota><!-- " + PEM_KEY + b"--></nota>",
    "pem-key-in-cdata": b"<nota><![CDATA[" + PEM_KEY + b"]]></nota>",
    # UTF-16LE with a BOM is what Windows PowerShell 5.1 redirection (`>`) writes.
    "pem-key-utf16le": b"\xff\xfe" + (BAG + PEM_KEY).decode().encode("utf-16-le"),
    "pem-key-utf32": PEM_KEY.decode().encode("utf-32-be"),
    "pem-key-nul-padded": bytes(16) + PEM_KEY,
    "pem-key-utf8-bom": b"\xef\xbb\xbf" + PEM_KEY,
    "pem-openssh-key": _pem("OPENSSH PRIVATE KEY", b"openssh-key-v1\x00"),
    "pem-pgp-private-key": _pem("PGP PRIVATE KEY BLOCK", bytes(8)),
    "pkcs12-ber-nss": BER_PFX,
}
SIGNATURE = (
    b'<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"><KeyInfo><X509Data>'
    b"<X509Certificate>"
    + base64.b64encode(CERTIFICATE)
    + b"</X509Certificate></X509Data></KeyInfo></Signature>"
)
# Signers wrap the base64 in lines (Java, nfephp); CRLF and a BOM add no boundary.
WRAPPED = SIGNATURE.replace(
    base64.b64encode(CERTIFICATE), base64.encodebytes(CERTIFICATE)
)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _refused_without_storage(world: CienciaWorld, body: bytes, name: str) -> None:
    before = delta(world)
    with observed() as seen:
        response = post(world, body, name=name)
    assert response.status_code == 422, response.status_code
    text = response.content.decode()
    assert CREDENTIAL in text
    assert REFUSED_TYPE not in text
    assert (seen.saves, seen.scans, seen.sends) == ([], [], [])
    assert delta(world) == before
    assert journal(world) == []


@pytest.mark.parametrize("name", NAMED)
def test_a_certificate_or_key_suffix_alone_refuses_without_storage(
    world: CienciaWorld, name: str
) -> None:
    """The bytes are an importable invoice; the declared XML MIME type is ignored."""
    _refused_without_storage(world, xml(1), name)


@pytest.mark.parametrize("case", list(RENAMED))
def test_a_renamed_standalone_credential_refuses_without_storage(
    world: CienciaWorld, case: str
) -> None:
    _refused_without_storage(world, RENAMED[case], "nota.xml")


ORDINARY = {
    "two-integers": NOT_A_CREDENTIAL,
    "certificate-prefix-with-trailing-bytes": CERTIFICATE + b"\x00trailing",
    "nested-sequence": _seq(_seq(_int(0)), _int(1)),
    "pem-public-key-after-text": BAG + _pem("PUBLIC KEY", NOT_A_CREDENTIAL),
    "ber-pkcs12-with-trailing-bytes": BER_PFX + b"trailing",
}


@pytest.mark.parametrize("case", list(ORDINARY))
def test_another_unaccepted_sequence_keeps_the_retained_refusal(
    world: CienciaWorld, case: str
) -> None:
    """Control: no standalone credential, so the ordinary private retention applies."""
    body = ORDINARY[case]
    with observed() as seen:
        response = post(world, body)
    assert response.status_code == 422, response.status_code
    text = response.content.decode()
    assert REFUSED_TYPE in text
    assert CREDENTIAL not in text
    assert len(quarantined(seen)) == 1
    with tenant_context(world.tenant_id):
        refused = DocumentIntake.objects.filter(
            document__sha256=sha256(body).hexdigest()
        )
        assert list(refused.values_list("state", flat=True)) == [
            IntakeState.REJECTED_TYPE
        ]
    assert journal(world) == []


@pytest.mark.parametrize("shape", ["one-line", "wrapped-crlf-bom"])
def test_a_signed_fiscal_xml_with_its_public_certificate_still_imports(
    world: CienciaWorld, shape: str
) -> None:
    """Control: a certificate embedded in a normally named invoice is not a file."""
    signature = SIGNATURE if shape == "one-line" else WRAPPED
    signed = xml(1).replace(b"</NFe>", signature + b"</NFe>", 1)
    assert signed != xml(1)
    if shape != "one-line":
        signed = b"\xef\xbb\xbf" + signed.replace(b"\n", b"\r\n")
    with observed() as seen:
        response = post(world, signed)
    assert response.status_code == 302, response.status_code
    assert len(quarantined(seen)) == 1
    assert (seen.sends, journal(world)) == ([], [])
