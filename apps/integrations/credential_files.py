"""Certificate and key files the firm never stores (ADR 0008 custody; ruling R3).

A submitted file is refused before storage when its basename has a certificate/key
suffix, its bytes carry a PEM certificate/key boundary anywhere, or they are a DER (or
BER) X.509 certificate, PKCS#12/PFX or PKCS#8 key container. Recognition is bounded and
structural: a few DER elements are read, nothing is decoded, decrypted or logged, and a
leading SEQUENCE tag alone never decides. A signed invoice embeds its public
certificate as bare base64, with no boundary, so it is none of these.
"""

import re
from typing import Final

CERTIFICATE_SUFFIXES: Final = (".pfx", ".p12", ".pem", ".key", ".cer", ".crt", ".der")
# Searched anywhere: RFC 7468 2 lets any text precede a boundary. A line anchor such
# as (?m)^\s* would rescan the rest of the payload from every newline (quadratic).
PEM: Final = re.compile(
    rb"-----BEGIN "
    rb"(?:(?:X509 |TRUSTED )?CERTIFICATE|(?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY"
    rb"|OPENSSH PRIVATE KEY|PGP PRIVATE KEY BLOCK|PKCS7|PKCS12)-----"
)
SEQUENCE: Final = 0x30
INTEGER: Final = 0x02
BIT_STRING: Final = 0x03
OCTET_STRING: Final = 0x04
OID: Final = 0x06
EXPLICIT_0: Final = 0xA0
LONG_FORM: Final = 0x80
MAX_LENGTH_BYTES: Final = 4
END_OF_CONTENTS: Final = b"\x00\x00"
# RFC 7292 4: an authSafe is PKCS #7 data or signedData.
AUTH_SAFE: Final = (
    bytes.fromhex("2a864886f70d010701"),
    bytes.fromhex("2a864886f70d010702"),
)
PFX_VERSION: Final = b"\x03"
KEY_VERSIONS: Final = (b"\x00", b"\x01")

Element = tuple[int, int, int]  # tag, first value byte, end of value


def _element(data: bytes, at: int, end: int) -> Element | None:
    """One DER or BER element starting at `at` and ending within `end`."""
    if at + 2 > end:
        return None
    tag, first = data[at], data[at + 1]
    if first == LONG_FORM:
        # BER's indefinite length (RFC 7292 allows BER; NSS writes it) runs to the
        # enclosing element's end, which bounds every read beneath it.
        return tag, at + 2, end
    if first < LONG_FORM:
        size, start = first, at + 2
    else:
        count = first - LONG_FORM
        if not 1 <= count <= MAX_LENGTH_BYTES or at + 2 + count > end:
            return None
        size, start = (
            int.from_bytes(data[at + 2 : at + 2 + count], "big"),
            at + 2 + count,
        )
    return (tag, start, start + size) if start + size <= end else None


def _children(data: bytes, parent: Element, limit: int = 3) -> list[Element]:
    """Up to `limit` consecutive elements inside `parent`; fewer if malformed."""
    found: list[Element] = []
    at = parent[1]
    while at < parent[2] and len(found) < limit:
        element = _element(data, at, parent[2])
        if element is None:
            return []
        found.append(element)
        at = element[2]
    return found


def _value(data: bytes, element: Element) -> bytes:
    return data[element[1] : element[2]]


def _der_container(data: bytes) -> bool:
    outer = _element(data, 0, len(data))
    if (
        outer is None
        or outer[0] != SEQUENCE
        or outer[2] != len(data)
        # BER's indefinite outer element is standalone only if end-of-contents ends it.
        or (data[1] == LONG_FORM and not data.endswith(END_OF_CONTENTS))
    ):
        return False
    parts = _children(data, outer)
    tags = [element[0] for element in parts]
    if tags == [SEQUENCE, SEQUENCE, BIT_STRING]:
        # RFC 5280 4.1: tbsCertificate, signatureAlgorithm, signatureValue; the TBS
        # opens with its explicit version or the serial number.
        tbs = _children(data, parts[0], limit=1)
        return bool(tbs) and tbs[0][0] in {EXPLICIT_0, INTEGER}
    if tags[:2] == [INTEGER, SEQUENCE] and _value(data, parts[0]) == PFX_VERSION:
        # RFC 7292 4: PFX version 3 and a ContentInfo naming its authSafe type.
        content = _children(data, parts[1], limit=1)
        return (
            bool(content)
            and content[0][0] == OID
            and _value(data, content[0]) in AUTH_SAFE
        )
    if (
        tags == [INTEGER, SEQUENCE, OCTET_STRING]
        and _value(data, parts[0]) in KEY_VERSIONS
    ):
        # RFC 5208 5 / RFC 5958 2: version, privateKeyAlgorithm, privateKey.
        algorithm = _children(data, parts[1], limit=1)
        return bool(algorithm) and algorithm[0][0] == OID
    if tags == [SEQUENCE, OCTET_STRING]:
        # RFC 5208 6: EncryptedPrivateKeyInfo: encryptionAlgorithm, encryptedData.
        algorithm = _children(data, parts[0], limit=1)
        return bool(algorithm) and algorithm[0][0] == OID
    return False


def credential_file(name: str, payload: bytes) -> bool:
    """Whether a submitted file is, or carries, a certificate or private key."""
    return (
        name.lower().endswith(CERTIFICATE_SUFFIXES)
        # UTF-16/32 text is the same boundary with NUL bytes between its characters.
        or PEM.search(payload.replace(b"\x00", b"")) is not None
        or _der_container(payload)
    )
