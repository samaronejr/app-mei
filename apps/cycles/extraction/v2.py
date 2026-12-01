"""Fiscal extraction v2; portal uploads retain the independent R1 extractor.

The official production XSD bundle NFSe-ESQUEMAS_XSD-v1.01-20260209 accepts
XML versions 1.00 and 1.01. RTC NT009 v1.01 changes the IBS/CBS groups, whose
contents are deliberately outside this extractor's stated-ISS contract.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Final
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

from apps.cycles.evidence import DocumentIntake, FieldOrigin
from apps.cycles.extraction import FieldValue
from apps.cycles.parsing import UnsafeDocument, parse_intake_xml
from apps.fiscal.validators import normalize_document

EXTRACTOR_VERSION: Final = "2"
KNOWN_VERSIONS: Final = frozenset({"1.00", "1.01"})
MAX_BYTES: Final = 5 * 1024 * 1024
VALUE_MAX: Final = 255
PARTY_LENGTHS: Final = {"CNPJ": 14, "CPF": 11}
NFE: Final = "{http://www.portalfiscal.inf.br/nfe}"
NFSE: Final = "{http://www.sped.fazenda.gov.br/nfse}"
STATE: Final = {
    "100": "autorizada",
    "150": "autorizada",
    "101": "cancelada",
    "151": "cancelada",
    "110": "denegada",
    "301": "denegada",
    "302": "denegada",
}
SUMMARY_STATE: Final = {
    "1": "autorizada",
    "2": "denegada",
    "3": "cancelada",
}


@dataclass(frozen=True, slots=True)
class FiscalExtraction:
    """Identity and suggestions read only from a clean original."""

    family: str
    key_namespace: str
    document_key: str
    fiscal_state: str
    fields: tuple[FieldValue, ...] = ()
    summary_only: bool = False
    note: str = ""
    authorized_on: date | None = None
    # The invoice's own ide/tpAmb: routing evidence, kept out of the semantic
    # digest.
    environment: str = ""


def _text(info: Element, path: str) -> str:
    return (info.findtext(path) or "").strip()


# SEFAZ ide/tpAmb: the environment an invoice was issued in.
TP_AMB: Final = {"1": "producao", "2": "homologacao"}
AUTHORIZING: Final = frozenset({"100", "150"})


def _bound(root: Element) -> tuple[Element, list[Element]] | None:
    """Return the one invoice and every DIRECT protocol it carries.

    Supported: a processed invoice with its direct protocol, a bare invoice, or
    its bare information node. Any other root or a second invoice is refused.
    Only a single direct protocol can prove anything; all of them still declare
    an environment that must agree with the invoice.
    """
    if not root.tag.startswith(NFE):
        return None
    invoices = len(list(root.iter(f"{NFE}infNFe")))
    if invoices == 0:
        code = "unsupported_fiscal_xml"
        raise UnsafeDocument(code)
    if invoices > 1:
        code = "multiple_fiscal_documents"
        raise UnsafeDocument(code)
    if root.tag == f"{NFE}infNFe":
        return root, []
    if root.tag == f"{NFE}NFe":
        info = root.find(f"{NFE}infNFe")
        protocols: list[Element] = []
    elif root.tag == f"{NFE}nfeProc":
        info = root.find(f"{NFE}NFe/{NFE}infNFe")
        protocols = root.findall(f"{NFE}protNFe/{NFE}infProt")
    else:
        code = "unsupported_fiscal_xml"
        raise UnsafeDocument(code)
    if info is None:
        code = "unsupported_fiscal_xml"
        raise UnsafeDocument(code)
    return info, protocols


def _single(node: Element, path: str) -> str | None:
    """Return the one value at `path`, or None when absent or duplicated."""
    found = node.findall(path)
    return (found[0].text or "").strip() if len(found) == 1 else None


def _environment(invoice: Element, protocols: list[Element]) -> str:
    """Return the invoice's tpAmb; contradictory bound declarations refuse it.

    Every direct protocol counts, even when competing ones prove nothing else.
    """
    declared = {
        (node.text or "").strip()
        for node in invoice.findall(f"{NFE}ide/{NFE}tpAmb")
        + [amb for protocol in protocols for amb in protocol.findall(f"{NFE}tpAmb")]
    }
    if len(declared) > 1:
        code = "environment_mismatch"
        raise UnsafeDocument(code)
    return _single(invoice, f"{NFE}ide/{NFE}tpAmb") or ""


def _proof(
    protocol: Element | None, key: str, invoice_amb: str
) -> tuple[str, date | None]:
    """Return the XML-derived state and authorization day of the bound protocol.

    Attributable: one value each of key, environment and status, for this key,
    in the invoice's own environment. A denial stays a denial; only 100/150 with
    one aware receipt time gives a day, on the São Paulo calendar.
    """
    if protocol is None:
        return "desconhecida", None
    status = _single(protocol, f"{NFE}cStat")
    if (
        _single(protocol, f"{NFE}chNFe") != key
        or _single(protocol, f"{NFE}tpAmb") != invoice_amb
        or invoice_amb not in TP_AMB
        or status is None
    ):
        return "desconhecida", None
    state = STATE.get(status, "desconhecida")
    if status not in AUTHORIZING:
        return state, None
    if len(protocol.findall(f"{NFE}dhRecbto")) > 1:
        # Conflicting decisive evidence proves neither the status nor a day.
        return "desconhecida", None
    return state, _receipt_day(protocol)


def _receipt_day(protocol: Element) -> date | None:
    """Return the one aware receipt time's São Paulo day; None otherwise.

    None for no receipt time, an unreadable or naive one, or one whose conversion
    falls outside the calendar.
    """
    try:
        instant = datetime.fromisoformat(_single(protocol, f"{NFE}dhRecbto") or "")
        if instant.tzinfo is None:
            return None
        return instant.astimezone(ZoneInfo("America/Sao_Paulo")).date()
    except (ValueError, OverflowError):
        return None


def _require_single_parties(invoice: Element) -> None:
    """Refuse an invoice whose issuer or recipient is declared more than once.

    One `emit` and at most one `dest`, each with a single CNPJ or CPF; no first
    declaration is chosen over a competing one.
    """
    for party in ("emit", "dest"):
        nodes = invoice.findall(f"{NFE}{party}")
        identifiers = [
            node
            for found in nodes
            for node in found.findall(f"{NFE}CNPJ") + found.findall(f"{NFE}CPF")
        ]
        if len(nodes) > 1 or len(identifiers) > 1:
            code = "ambiguous_party"
            raise UnsafeDocument(code)


def _civil_day(tag: str, value: str) -> str | None:
    """Return the `YYYY-MM-DD` day an issue declaration states; None if malformed.

    A legacy `dEmi` is exactly that day; a `dhEmi` is an aware timestamp written on
    it. Ten sliced characters never make a day by themselves.
    """
    day = value if tag == "dEmi" else value[:10]
    try:
        canonical = date.fromisoformat(day).isoformat() == day
        aware = tag == "dEmi" or datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return None
    return day if canonical and aware else None


def _issue_date(info: Element, alternatives: tuple[str, ...]) -> tuple[FieldValue, ...]:
    """Read the invoice's one direct issue declaration (ruling R2).

    Every `dhEmi` and `dEmi` is counted before any blank or malformed value is
    discarded, so neither document order nor tag precedence picks a day: a second
    declaration refuses the observation even when both agree. A lone blank value
    is absent; a lone malformed one is refused.
    """
    found = [
        (path, (node.text or "").strip())
        for path in alternatives
        for node in info.findall("/".join(NFE + part for part in path.split("/")))
    ]
    if len(found) > 1:
        code = "ambiguous_issue_date"
        raise UnsafeDocument(code)
    if not found or not found[0][1]:
        return ()
    path, value = found[0]
    day = _civil_day(path.rsplit("/", 1)[-1], value)
    if day is None:
        code = "invalid_issue_date"
        raise UnsafeDocument(code)
    return (FieldValue("issue_date", day, FieldOrigin.XML, path),)


def _fields(
    info: Element, namespace: str, paths: dict[str, tuple[str, ...]]
) -> tuple[FieldValue, ...]:
    fields: list[FieldValue] = []
    for name, alternatives in paths.items():
        if name == "issue_date" and namespace == NFE:
            fields.extend(_issue_date(info, alternatives))
            continue
        for path in alternatives:
            qualified = "/".join(namespace + part for part in path.split("/"))
            value = _text(info, qualified)
            if not value:
                continue
            if len(value) > VALUE_MAX:
                code = "field_too_long"
                raise UnsafeDocument(code)
            if name.endswith("_id"):
                value = normalize_document(value)
                tag = path.rsplit("/", 1)[-1]
                if (
                    len(value) != PARTY_LENGTHS[tag]
                    or not value.isascii()
                    or not value.isalnum()
                    or (tag == "CPF" and not value.isdecimal())
                ):
                    code = "invalid_party_id"
                    raise UnsafeDocument(code)
            if name == "issue_date":
                value = value[:10]
            fields.append(FieldValue(name, value, FieldOrigin.XML, path))
            break
    return tuple(fields)


def extract(intake: DocumentIntake, payload: bytes) -> FiscalExtraction:
    """Read only clean, capped XML; DTD/entity refusals propagate to the caller."""
    if len(payload) > MAX_BYTES:
        code = "too_large"
        raise UnsafeDocument(code)
    root = parse_intake_xml(intake, payload)
    if root.tag == f"{NFE}resNFe":
        return FiscalExtraction(
            family="nfe",
            key_namespace="sefaz",
            document_key=_text(root, f"{NFE}chNFe"),
            fiscal_state=SUMMARY_STATE.get(
                _text(root, f"{NFE}cSitNFe"), "desconhecida"
            ),
            fields=_fields(
                root,
                NFE,
                {
                    "emitente_id": ("CNPJ", "CPF"),
                    "emitente_name": ("xNome",),
                    "issue_date": ("dhEmi", "dEmi"),
                    "total": ("vNF",),
                },
            ),
            summary_only=True,
        )
    bound = _bound(root)
    if bound is not None:
        invoice, protocols = bound
        protocol = protocols[0] if len(protocols) == 1 else None
        _require_single_parties(invoice)
        identifier = invoice.get("Id", "")
        if not identifier.startswith("NFe"):
            code = "missing_fiscal_key"
            raise UnsafeDocument(code)
        invoice_amb = _environment(invoice, protocols)
        state, authorized_on = _proof(protocol, identifier[3:], invoice_amb)
        return FiscalExtraction(
            family="nfe",
            key_namespace="sefaz",
            document_key=identifier[3:],
            authorized_on=authorized_on,
            environment=TP_AMB.get(invoice_amb, ""),
            fiscal_state=state,
            fields=_fields(
                invoice,
                NFE,
                {
                    "emitente_id": ("emit/CNPJ", "emit/CPF"),
                    "destinatario_id": ("dest/CNPJ", "dest/CPF"),
                    "emitente_name": ("emit/xNome",),
                    "destinatario_name": ("dest/xNome",),
                    "issue_date": ("ide/dhEmi", "ide/dEmi"),
                    "total": ("total/ICMSTot/vNF",),
                },
            ),
        )
    info = root.find(f"{NFSE}infNFSe")
    if root.tag != f"{NFSE}NFSe" or info is None:
        code = "unsupported_fiscal_xml"
        raise UnsafeDocument(code)
    key = info.get("Id", "")
    if root.get("versao") not in KNOWN_VERSIONS:
        return FiscalExtraction(
            "nfse_nacional",
            "nacional",
            key,
            "desconhecida",
            note="layout nao reconhecido",
        )
    return FiscalExtraction(
        family="nfse_nacional",
        key_namespace="nacional",
        document_key=key,
        fiscal_state="autorizada",
        fields=_fields(
            info,
            NFSE,
            {
                "prestador_id": (
                    "emit/CNPJ",
                    "emit/CPF",
                    "DPS/infDPS/prest/CNPJ",
                    "DPS/infDPS/prest/CPF",
                ),
                "tomador_id": ("DPS/infDPS/toma/CNPJ", "DPS/infDPS/toma/CPF"),
                "prestador_name": ("emit/xNome",),
                "tomador_name": ("DPS/infDPS/toma/xNome",),
                "issue_date": ("DPS/infDPS/dhEmi",),
                "competence": ("DPS/infDPS/dCompet",),
                "municipality_incidence": ("cLocIncid",),
                "total": ("DPS/infDPS/valores/vServPrest/vServ",),
                "iss_stated": ("valores/vISSQN",),
                "iss_withheld_flag": ("DPS/infDPS/valores/trib/tribMun/tpRetISSQN",),
            },
        ),
    )
