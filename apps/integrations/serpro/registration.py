"""Closed SERPRO operation registration with live authority and budget policies."""

from typing import TYPE_CHECKING, Final, Literal

from django.utils import timezone

from apps.audit.models import Event
from apps.authz.services import can
from apps.cycles.evidence import CLEAN_STATES, ScanVerdict
from apps.integrations.authority import authority_for
from apps.integrations.budget import BudgetPolicy
from apps.integrations.call_contracts import (
    AdmissionDeniedError,
    Operation,
    register_operation,
)
from apps.integrations.call_models import CallState, FirmProviderCall, ProviderCall
from apps.integrations.firm_calls import FirmOperation, register_firm_operation
from apps.integrations.models import FirmAuthorizationStatus
from apps.integrations.serpro.firm_budget import FirmBudgetPolicy
from apps.integrations.serpro.work import CLIENT_ABSENT, firm_block
from apps.obligations.models import AcquisitionOrigin, Document

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from apps.integrations.call_dispatch import Dispatch


SUBMITTED: Final = "integrations.firm_authorization_submitted"
MANAGE: Final = "fiscal.authority.manage"
CATALOG: Final[
    tuple[
        tuple[
            str,
            Literal["issuance", "read"],
            Literal["nao_faturada", "emissao", "consulta"],
        ],
        ...,
    ]
] = (
    ("SP-SIT-P", "issuance", "nao_faturada"),
    ("SP-SIT-R", "issuance", "emissao"),
    ("SP-PAG", "read", "consulta"),
    ("SP-COMP", "issuance", "emissao"),
    ("SP-DAS", "issuance", "emissao"),
)


def scanned_private_document(document: Document) -> bool:
    """Require a clean staff-intake scan before reading a signature."""
    return (
        not document.portal_visible
        and document.acquisition_origin == AcquisitionOrigin.UPLOAD_STAFF
        and document.purged_at is None
        and document.intakes.filter(
            state__in=CLEAN_STATES,
            verdict=ScanVerdict.CLEAN,
            scanned_at__isnull=False,
        ).exists()
    )


def firm_authority(call: FirmProviderCall) -> bool:
    """Use the immutable submit event to recheck the actual initiator under locks."""
    authorization = call.authorization
    event = (
        Event.objects.select_related("actor")
        .filter(
            action=SUBMITTED,
            object_type="FirmAuthorization",
            object_id=str(authorization.pk),
            metadata__connection=str(call.connection_id),
        )
        .first()
    )
    return (
        event is not None
        and event.actor is not None
        and can(event.actor, MANAGE, tenant_id=call.tenant_id)
        and authorization.status == FirmAuthorizationStatus.ENVIADO
        and authorization.valid_until is not None
        and authorization.valid_until >= timezone.localdate()
        and scanned_private_document(authorization.signed_document)
    )


def client_authority(call: ProviderCall) -> bool:
    """Both the firm's accepted termo and the client's service authority must hold.

    A refusal names its cause (AXRM-045): the firm's block, or the client's own
    absent authority; dispatch records it with the refusal.
    """
    block = firm_block(call.link.connection)
    if block:
        raise AdmissionDeniedError(CallState.AUTHORITY, reason=block)
    if not authority_for(call.client, call.operation, link=call.link).usable:
        raise AdmissionDeniedError(CallState.AUTHORITY, reason=CLIENT_ABSENT)
    authorized = True
    if authorized and call.operation == "SP-SIT-R":
        from apps.integrations.serpro.sitfis import admit_emission  # noqa: PLC0415

        admit_emission(call)
    if authorized and call.operation == "SP-DAS":
        from apps.integrations.serpro.pgmei import guide_admission  # noqa: PLC0415

        return guide_admission(call)
    return authorized


def emission_wire_guard(dispatch: "Dispatch") -> "AbstractContextManager[None]":
    """Bind only the paid SITFIS operation to its final wire-permit context."""
    from apps.integrations.serpro.sitfis import wire_guard  # noqa: PLC0415

    return wire_guard(dispatch)


def receipt_unsent_owner(call: ProviderCall) -> None:
    """Assign the receipt the pre-dispatch bound ended, before its budget."""
    from apps.integrations.serpro.payments import own_unissued_receipt  # noqa: PLC0415

    own_unissued_receipt(call)


def register_serpro_operations() -> None:
    """Register no declarations and no permissive generic provider operation."""
    for code, kind, billing in CATALOG:
        register_operation(
            Operation(
                code,
                "serpro",
                # Reserve, claim and dispatch already fence on this revision.
                "v2" if code in {"SP-SIT-P", "SP-SIT-R"} else "v1",
                kind,
                "federal_checks",
                billing,
                BudgetPolicy(client_authority),
                wire_guard=emission_wire_guard if code == "SP-SIT-R" else None,
                unsent_owner=receipt_unsent_owner if code == "SP-COMP" else None,
            )
        )
    register_firm_operation(
        FirmOperation("SP-TERMO", "serpro", "v1", FirmBudgetPolicy(firm_authority))
    )
