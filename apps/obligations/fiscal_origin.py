"""The CURRENT producer of a fiscal identity, read from its current revision.

`FiscalDocument.source` and `provider` record the identity's FIRST acquisition and never
move. Who supplied the current head is a separate fact: the shared writer records the
validated server-side producer on each new revision, with a provider only for provider
capture, and this one rule reads it back in Python and in SQL alike (ruling R1).

A revision written before producers were recorded is neutral unless it carries a mark
only capture writes: `role_basis="capture_binding"` proves capture by Focus, and
`status_basis="provider_snapshot"` proves capture without naming the provider. Recorded
producer data that is malformed, or that contradicts those marks, is neutral; it never
falls through to them.
"""

from typing import Final

from django.db.models import Case, CharField, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact

CAPTURED: Final = "captura"
STAFF: Final = "importacao_equipe"
PORTAL: Final = "upload_cliente"
UNKNOWN: Final = "desconhecida"
HUMAN: Final = (STAFF, PORTAL)
# The only provider a capture binding proves (`fiscal_ingest._binding`).
CAPTURE_PROVIDER: Final = "focus"

LABELS: Final = {
    CAPTURED: "Capturado do provedor",
    STAFF: "Importado pela equipe",
    PORTAL: "Enviado pelo cliente",
    UNKNOWN: "Origem atual não identificada",
}


def current_origin(provenance: object) -> tuple[str, str]:
    """Return a revision's producer and its proved provider, from its provenance."""
    if not isinstance(provenance, dict):
        return UNKNOWN, ""
    binding = provenance.get("role_basis") == "capture_binding"
    snapshot = provenance.get("status_basis") == "provider_snapshot"
    if "source" not in provenance and "provider" not in provenance:
        # Written before producers were recorded: only a capture-only mark proves one.
        if binding or snapshot:
            return CAPTURED, CAPTURE_PROVIDER if binding else ""
        return UNKNOWN, ""
    source = provenance.get("source")
    if source == CAPTURED and provenance.get("provider") == CAPTURE_PROVIDER:
        return CAPTURED, CAPTURE_PROVIDER
    if source in HUMAN and "provider" not in provenance and not (binding or snapshot):
        return source, ""
    return UNKNOWN, ""


def _equals(field: str, key: str, value: str) -> Q:
    # Key text, never NULL, so a negated test cannot turn unknown into false. The
    # field path may cross the current-revision join; the key is one JSON member.
    text = Coalesce(KeyTextTransform(key, field), Value(""), output_field=CharField())
    return Q(Exact(text, value))


def _facts(field: str) -> tuple[Q, Q, Q]:
    recorded = Q(**{f"{field}__has_key": "source"}) | Q(
        **{f"{field}__has_key": "provider"}
    )
    captured = _equals(field, "source", CAPTURED) & _equals(
        field, "provider", CAPTURE_PROVIDER
    )
    marked = _equals(field, "role_basis", "capture_binding") | _equals(
        field, "status_basis", "provider_snapshot"
    )
    return recorded, captured, marked


def current_origin_sql(field: str, *, label: bool = False) -> Case:
    """Return `current_origin`'s producer (or its label) over a provenance field."""

    def value(origin: str) -> Value:
        return Value(LABELS[origin] if label else origin)

    recorded, captured, marked = _facts(field)
    unmarked = ~Q(**{f"{field}__has_key": "provider"}) & ~marked
    return Case(
        When(recorded & captured, then=value(CAPTURED)),
        *(
            When(
                recorded & _equals(field, "source", origin) & unmarked,
                then=value(origin),
            )
            for origin in HUMAN
        ),
        When(recorded, then=value(UNKNOWN)),
        When(marked, then=value(CAPTURED)),
        default=value(UNKNOWN),
        output_field=CharField(),
    )


def current_provider_sql(field: str) -> Case:
    """Return `current_origin`'s proved provider over a provenance field."""
    recorded, captured, _ = _facts(field)
    return Case(
        When(recorded & captured, then=Value(CAPTURE_PROVIDER)),
        When(recorded, then=Value("")),
        When(
            _equals(field, "role_basis", "capture_binding"),
            then=Value(CAPTURE_PROVIDER),
        ),
        default=Value(""),
        output_field=CharField(),
    )
