"""Termo generation, signed-upload checks and firm submission (AXRM-013 step 3)."""

import base64
import hashlib
import io
import json
from datetime import UTC, date, timedelta
from functools import partial
from importlib import import_module
from pathlib import Path
from uuid import UUID, uuid4
from xml.etree.ElementTree import Element

import pytest
from defusedxml import ElementTree
from django.apps import apps as django_apps
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.utils import timezone
from pytest_django.fixtures import SettingsWrapper

from apps.accounts.models import User
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake, IntakeState, ScanVerdict
from apps.cycles.openers import TENANT_EVALUATORS, evaluate_tenant_exceptions
from apps.integrations import firm_calls
from apps.integrations.call_contracts import AdmissionDeniedError
from apps.integrations.call_models import FirmProviderCall
from apps.integrations.firm_calls import (
    FirmAdapter,
    FirmClaim,
    firm_claim,
    firm_perform,
)
from apps.integrations.models import (
    ClientProviderLink,
    FirmAuthorization,
    ProviderConnection,
)
from apps.integrations.serpro import authorization
from apps.integrations.serpro.adapter import SerproAdapter
from apps.integrations.serpro.authorization import TermoSubmission, submit_termo
from apps.integrations.serpro.codec import Parties
from apps.integrations.serpro.models import ACTIVE_STATES, FirmIntegrationIssue
from apps.integrations.serpro.qualification import SyntheticTermo, synthetic_termo
from apps.integrations.serpro.termo import (
    MAX_XML,
    SIGNATURE_NS,
    LegalNotices,
    SignedTermo,
    TermoDraft,
    TermoInvalidoError,
    read_signed_termo,
    unsigned_termo,
)
from apps.integrations.serpro.termo_state import termo_head, termo_in_force
from apps.integrations.serpro.work import (
    PROC_MISSING,
    UNCERTAIN,
    evaluate_termo_conditions,
    own_firm_condition,
)
from apps.integrations.services import (
    IntegrationConflictError,
    transition_connection_status,
)
from apps.obligations.models import AcquisitionOrigin, Document
from apps.tenants.models import Membership, TenantRole
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations.serpro_support import CONTRATANTE, FIRM

pytestmark = pytest.mark.django_db(transaction=True)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "providers" / "serpro"
SYNTHETIC_PROCURADOR = "synthetic-termo-procurador"
NOTICES = LegalNotices(
    "Autorizacao sintetica.", "Somente dados ficticios.", "Qualificacao local."
)
SIGNATURE = (
    f'<Signature xmlns="{SIGNATURE_NS}"><SignedInfo/>'
    "<SignatureValue>AQ==</SignatureValue><KeyInfo><X509Data>"
    "<X509Certificate>AQ==</X509Certificate></X509Data></KeyInfo></Signature>"
).encode()


def denial(code: str) -> bytes:
    return json.dumps(
        {"status": 403, "mensagens": [{"codigo": code, "texto": "x"}], "dados": "{}"}
    ).encode()


# 020 is the termo's own refusal; 016 is the platform's credentials (A6, AXRM-045).
DENIAL_020 = denial("AcessoNegado-ICGERENCIADOR-020")


def shape(element: Element) -> tuple[str, dict[str, str], list[object]]:
    return element.tag, dict(element.attrib), [shape(child) for child in element]


def signed(unsigned: bytes) -> bytes:
    return unsigned.replace(
        b"</termoDeAutorizacao>", SIGNATURE + b"</termoDeAutorizacao>"
    )


def accepted(expiry: date | None = None) -> Reply:
    until = expiry or timezone.localdate() + timedelta(days=30)
    return Reply(
        body=json.dumps(
            {
                "status": 200,
                "mensagens": [],
                "dados": json.dumps(
                    {
                        "autenticar_procurador_token": SYNTHETIC_PROCURADOR,
                        "data_hora_expiracao": f"{until.isoformat()}T00:00:00",
                    }
                ),
            }
        ).encode()
    )


@pytest.fixture
def world(settings: SettingsWrapper, tmp_path: Path) -> SyntheticTermo:
    settings.MEDIA_ROOT = tmp_path
    settings.PROVIDERS_PAUSED = False
    settings.SERPRO_PAUSED = False
    settings.SERPRO_ENVIRONMENT = "fake"
    settings.PROVIDER_GLOBAL_MONTHLY_CAP_BRL = {"serpro": "0"}
    return synthetic_termo("fake")


def submit(
    world: SyntheticTermo,
    origin: str,
    *,
    version: int = 1,
    actor: User | None = None,
    document_id: UUID | None = None,
) -> str:
    return submit_termo(
        actor or world.actor,
        world.tenant.pk,
        TermoSubmission(
            world.connection.pk,
            document_id or world.document.pk,
            version,
            world.parties,
            origin,
        ),
    ).state


def stage_document(world: SyntheticTermo, raw: bytes) -> UUID:
    with tenant_context(world.tenant.pk):
        key = default_storage.save(f"termo/{uuid4()}.xml", ContentFile(raw))
        document = Document.objects.create(
            tenant=world.tenant,
            client=world.client,
            uploaded_by=world.actor,
            storage_key=key,
            sha256=hashlib.sha256(raw).hexdigest(),
            byte_size=len(raw),
            original_filename="termo.xml",
            content_type="application/xml",
            client_upload=False,
            portal_visible=False,
            acquisition_origin=AcquisitionOrigin.UPLOAD_STAFF,
            retention_class="operational",
        )
        DocumentIntake.objects.create(
            tenant=world.tenant,
            client=world.client,
            document=document,
            state=IntakeState.VERIFIED,
            verdict=ScanVerdict.CLEAN,
            scan_engine="synthetic",
            scanned_at=timezone.now(),
        )
        return document.pk


def active_issues(world: SyntheticTermo) -> list[str]:
    with tenant_context(world.tenant.pk):
        return list(
            FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES).values_list(
                "reason", flat=True
            )
        )


def test_unsigned_termo_reproduces_the_pinned_official_structure() -> None:
    # Given the structure pinned from the official AUTENTICAPROCURADOR model.
    fixture = ElementTree.fromstring((FIXTURES / "termo_unsigned.xml").read_bytes())
    texts = {child.tag: child.attrib for child in fixture[0]}
    draft = TermoDraft(
        "Contratante sintetico",
        "Escritorio sintetico",
        date(2026, 10, 25),
        date(2027, 10, 25),
        LegalNotices(
            texts["termo"]["texto"],
            texts["avisoLegal"]["texto"],
            texts["finalidade"]["texto"],
        ),
    )
    # When Axorim generates the draft the firm signs outside Axorim.
    generated = ElementTree.fromstring(
        unsigned_termo(Parties(CONTRATANTE, FIRM, FIRM), draft)
    )
    # Then every tag, attribute and order matches, and nothing is signed here.
    assert shape(generated) == shape(fixture)
    assert generated.find(f"{{{SIGNATURE_NS}}}Signature") is None


def _draft(signed_on: date, valid_until: date) -> bytes:
    return unsigned_termo(
        Parties(CONTRATANTE, FIRM, FIRM),
        TermoDraft("Contratante", "Escritorio", signed_on, valid_until, NOTICES),
    )


VALID = _draft(date(2026, 10, 25), date(2027, 10, 25))


@pytest.mark.parametrize(
    "raw",
    [
        VALID,
        signed(VALID.replace(FIRM.encode(), b"11444777000161")),
        signed(
            VALID.replace(
                b"<termoDeAutorizacao>",
                b'<!DOCTYPE termoDeAutorizacao [<!ENTITY x "y">]><termoDeAutorizacao>',
                1,
            )
        ),
        signed(VALID) + b" " * MAX_XML,
        signed(VALID.replace(b"20271025", b"20251025")),
        signed(VALID).replace(b"<SignatureValue>AQ==", b"<SignatureValue>!!", 1),
    ],
    ids=["unsigned", "other-firm", "dtd", "oversized", "inverted-dates", "bad-b64"],
)
def test_signed_upload_is_checked_before_any_submission(raw: bytes) -> None:
    # Given an upload that is unsigned, misattributed, hostile or malformed.
    # When the boundary inspects it, then it is refused without echoing contents.
    with pytest.raises(TermoInvalidoError):
        read_signed_termo(raw, Parties(CONTRATANTE, FIRM, FIRM))
    assert read_signed_termo(
        signed(VALID), Parties(CONTRATANTE, FIRM, FIRM)
    ) == SignedTermo(date(2026, 10, 25), date(2027, 10, 25))


def test_second_caller_with_the_rendered_version_conflicts_without_writes(
    world: SyntheticTermo,
) -> None:
    # Given two operators who rendered the same connection version.
    with FakeSerpro((accepted(), accepted())) as peer:
        first = submit(world, peer.origin)
        # When the second submits after the first one committed.
        with pytest.raises(IntegrationConflictError):
            submit(world, peer.origin)
        # Then only one signed termo reached SERPRO.
        assert len(peer.requests) == 1
    assert first == "sucesso"
    with tenant_context(world.tenant.pk):
        assert FirmProviderCall.objects.count() == 1
        assert sorted(FirmAuthorization.objects.values_list("status", flat=True)) == [
            "aceito",
            "enviado",
        ]


def test_staff_without_authority_capability_is_refused_without_rows(
    world: SyntheticTermo,
) -> None:
    # Given a staff accountant (fiscal.authority.manage is Owner/Ops only).
    staff = User.objects.create_user(email=f"staff-{uuid4().hex}@example.test")
    Membership.objects.create(
        tenant=world.tenant, user=staff, role=TenantRole.STAFF_ACCOUNTANT
    )
    with FakeSerpro((accepted(),)) as peer:
        # When the staff member tries to submit, then the capability refuses first.
        with pytest.raises(PermissionDenied):
            submit(world, peer.origin, actor=staff)
        assert peer.requests == []
    with tenant_context(world.tenant.pk):
        assert not FirmAuthorization.objects.exists()
        assert not FirmProviderCall.objects.exists()


def test_unscanned_upload_is_refused_before_any_submission(
    world: SyntheticTermo,
) -> None:
    # Given the signed XML is still in quarantine.
    with tenant_context(world.tenant.pk):
        DocumentIntake.objects.filter(document=world.document).update(
            state=IntakeState.QUARANTINED, scanned_at=None
        )
    with FakeSerpro((accepted(),)) as peer:
        # When an operator submits it, then nothing is read, recorded or sent.
        with pytest.raises(TermoInvalidoError):
            submit(world, peer.origin)
        assert peer.requests == []
    with tenant_context(world.tenant.pk):
        assert not FirmAuthorization.objects.exists()


def test_accepted_termo_records_its_validity_and_resolves_firm_work(
    world: SyntheticTermo,
) -> None:
    # Given owned firm work for a missing procurador authorization.
    with tenant_context(world.tenant.pk):
        own_firm_condition(world.connection, PROC_MISSING, [])
    expiry = timezone.localdate() + timedelta(days=30)
    with FakeSerpro((accepted(expiry=expiry),)) as peer:
        # When the scanned signed termo is submitted through the firm journal.
        assert submit(world, peer.origin) == "sucesso"
        [request] = peer.requests
        # Then the request carries exactly the stored signed bytes, base64-encoded.
        assert (request.method, request.path) == ("POST", "/Apoiar")
        dados = json.loads(json.loads(request.body)["pedidoDados"]["dados"])
        with default_storage.open(world.document.storage_key, "rb") as stored:
            assert base64.b64decode(dados["xml"]) == stored.read()
    with tenant_context(world.tenant.pk):
        head = termo_head(world.connection.pk)
        assert head is not None
        # The shorter of the termo's vigencia and the provider's token expiry.
        assert (head.status, head.valid_until) == ("aceito", expiry)
        assert termo_in_force(world.connection.pk, timezone.localdate())
    assert active_issues(world) == []


@pytest.mark.parametrize(
    "reply",
    [
        Reply(status=403, body=DENIAL_020),
        Reply(status=400, body=b'{"status":400,"mensagens":[],"dados":"{}"}'),
    ],
    ids=["403-020", "400"],
)
def test_refused_termo_is_recorded_and_owned_by_the_firm(
    world: SyntheticTermo, reply: Reply
) -> None:
    # Given SERPRO refuses the signed termo.
    with FakeSerpro((reply,)) as peer:
        # When it is submitted, then it is sent once and never retried.
        assert submit(world, peer.origin) in {"negada", "falhou"}
        assert len(peer.requests) == 1
    with tenant_context(world.tenant.pk):
        head = termo_head(world.connection.pk)
        assert head is not None
        assert head.status == "recusado"
        assert not termo_in_force(world.connection.pk, timezone.localdate())
        issue = FirmIntegrationIssue.objects.get(state="aberta")
        assert (issue.reason, issue.owner_id) == (PROC_MISSING, world.actor.pk)


def test_malformed_successful_termo_is_owned_without_another_submission(
    world: SyntheticTermo,
) -> None:
    # Given a complete 200 without the promised token or expiration fields.
    malformed = Reply(body=b'{"status":200,"mensagens":[],"dados":"{}"}')
    with FakeSerpro((malformed, accepted())) as peer:
        # When the normal signed-termo service cannot complete domain acceptance,
        # then the unresolved outcome is returned; nothing raises once it is final.
        assert submit(world, peer.origin) == "incerta"
        assert len(peer.requests) == 1
    # Then its unresolved outcome is owned, never accepted or automatically resent.
    with tenant_context(world.tenant.pk):
        call = FirmProviderCall.objects.get()
        assert (call.state, call.provider_code) == (
            "incerta",
            "resposta_termo_invalida",
        )
        assert not FirmAuthorization.objects.filter(status="aceito").exists()
        issues = list(FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES))
        assert len(issues) == 1
        [issue] = issues
        assert (issue.reason, issue.owner_id) == (UNCERTAIN, world.actor.pk)
        assert issue.connection_id == world.connection.pk
        assert issue.evidence_refs == [str(call.pk)]
    assert firm_claim(world.tenant.pk, call.pk) is None


def issued(dados: object) -> Reply:
    return Reply(
        body=json.dumps({"status": 200, "mensagens": [], "dados": dados}).encode()
    )


def with_expiry(expiry: str, value: str = SYNTHETIC_PROCURADOR) -> Reply:
    return issued(
        json.dumps(
            {"autenticar_procurador_token": value, "data_hora_expiracao": expiry}
        )
    )


def cached(*headers: tuple[str, str]) -> Reply:
    return Reply(status=304, body=b"", headers=headers)


ETAG = ("etag", f'"autenticar_procurador_token:{SYNTHETIC_PROCURADOR}"')
UNUSABLE = {
    "dados-array": issued("[]"),
    "dados-null": issued(None),
    "token-not-a-token": with_expiry("2027-01-01T00:00:00", value="not a token!"),
    "expiry-garbage": with_expiry("amanha"),
    "body-not-json": Reply(body=b"<html>ok</html>"),
    "304-without-etag": cached(("expires", "Fri, 01 Jan 2027 00:00:00 GMT")),
    "expiry-beyond-datetime-range": with_expiry("9999-12-31T23:59:59-03:00"),
    "expiry-before-datetime-range": with_expiry("0001-01-01T00:00:00+14:00"),
    "304-expires-beyond-datetime-range": cached(
        ETAG, ("expires", "Fri, 31 Dec 9999 23:59:59 -0300")
    ),
}


@pytest.mark.parametrize("name", list(UNUSABLE))
def test_unusable_complete_termo_success_is_owned_and_returned(
    world: SyntheticTermo, name: str
) -> None:
    # Given a complete reply whose token or expiry cannot be used or represented.
    with FakeSerpro((UNUSABLE[name], accepted())) as peer:
        # When it is submitted, then the unresolved outcome is returned, not raised.
        assert submit(world, peer.origin) == "incerta"
        assert len(peer.requests) == 1
    # Then it was never accepted, and it is owned firm work naming the call.
    with tenant_context(world.tenant.pk):
        call = FirmProviderCall.objects.get()
        assert (call.state, call.provider_code) == (
            "incerta",
            "resposta_termo_invalida",
        )
        assert not FirmAuthorization.objects.filter(status="aceito").exists()
        owned = FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
        assert [(i.reason, i.owner_id, i.evidence_refs) for i in owned] == [
            (UNCERTAIN, world.actor.pk, [str(call.pk)])
        ]
    assert firm_claim(world.tenant.pk, call.pk) is None


def test_latest_representable_expiry_is_accepted_up_to_the_signed_vigencia(
    world: SyntheticTermo,
) -> None:
    # Given a token valid until the last representable UTC second.
    with FakeSerpro((with_expiry("9999-12-31T20:59:59-03:00"),)) as peer:
        assert submit(world, peer.origin) == "sucesso"
    # Then the signed termo's own vigencia bounds the accepted validity.
    with tenant_context(world.tenant.pk):
        head = termo_head(world.connection.pk)
        assert head is not None
        assert (head.status, head.valid_until) == (
            "aceito",
            timezone.localdate() + timedelta(days=365),
        )


@pytest.mark.parametrize("age", ["an-hour-ago", "2020-01-01"])
def test_already_expired_termo_success_is_owned_as_expired_not_accepted(
    world: SyntheticTermo, age: str
) -> None:
    # Given open firm work for the missing authorization.
    with tenant_context(world.tenant.pk):
        own_firm_condition(world.connection, PROC_MISSING, [])
    expiry = (
        (timezone.now() - timedelta(hours=1)).astimezone(UTC).isoformat()
        if age == "an-hour-ago"
        else "2020-01-01T00:00:00"
    )
    with FakeSerpro((with_expiry(expiry), accepted())) as peer:
        # When SERPRO answers with a token that has already expired.
        assert submit(world, peer.origin) == "falhou"
        assert len(peer.requests) == 1
    # Then it is recorded expired, not in force, and the firm work stays open.
    with tenant_context(world.tenant.pk):
        call = FirmProviderCall.objects.get()
        assert (call.state, call.http_status, call.provider_code) == (
            "falhou",
            200,
            "termo_expirado",
        )
        head = termo_head(world.connection.pk)
        assert head is not None
        assert head.status == "expirado"
        assert not FirmAuthorization.objects.filter(status="aceito").exists()
        assert not termo_in_force(world.connection.pk, timezone.localdate())
    assert active_issues(world) == [PROC_MISSING]
    # The expired reply itself owns the work: the issue now names its call.
    with tenant_context(world.tenant.pk):
        [issue] = FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
        assert issue.evidence_refs == [str(call.pk)]
    assert firm_claim(world.tenant.pk, call.pk) is None


def test_expired_termo_opens_firm_work_and_sends_nothing(world: SyntheticTermo) -> None:
    # Given a correctly signed termo whose vigencia already ended.
    today = timezone.localdate()
    raw = signed(
        unsigned_termo(
            world.parties,
            TermoDraft(
                "Contratante",
                "Escritorio",
                today - timedelta(days=400),
                today - timedelta(days=35),
                NOTICES,
            ),
        )
    )
    document_id = stage_document(world, raw)
    with FakeSerpro((accepted(),)) as peer:
        # When an operator submits it, then the refusal precedes any submission.
        with pytest.raises(TermoInvalidoError):
            submit(world, peer.origin, document_id=document_id)
        assert peer.requests == []
    assert active_issues(world) == [PROC_MISSING]
    with tenant_context(world.tenant.pk):
        assert not FirmAuthorization.objects.exists()


def sweep(world: SyntheticTermo, today: date) -> None:
    with tenant_context(world.tenant.pk):
        evaluate_tenant_exceptions(world.tenant, today=today)


def test_daily_sweep_owns_a_missing_or_expired_termo_for_a_connection_in_use(
    world: SyntheticTermo,
) -> None:
    today = timezone.localdate()
    # Given a SERPRO connection that no client uses yet: nothing to own.
    assert evaluate_termo_conditions in TENANT_EVALUATORS
    sweep(world, today)
    assert active_issues(world) == []
    # When a client link starts using it without a termo, the daily openers own it.
    with tenant_context(world.tenant.pk):
        ClientProviderLink.objects.create(
            tenant=world.tenant,
            client=world.client,
            connection=world.connection,
            provider_company_ref="synthetic-sweep",
            status="ativa",
        )
    sweep(world, today)
    sweep(world, today)
    assert active_issues(world) == [PROC_MISSING]
    # Then an accepted termo resolves it until its validity ends.
    expiry = today + timedelta(days=30)
    with FakeSerpro((accepted(expiry=expiry),)) as peer:
        assert submit(world, peer.origin) == "sucesso"
    sweep(world, expiry)
    assert active_issues(world) == []
    sweep(world, expiry + timedelta(days=1))
    assert active_issues(world) == [PROC_MISSING]


class CrashError(Exception):
    """The worker process dying at a chosen point of a termo submission."""


@pytest.mark.parametrize(
    "case", ["after-final", "renewal-after-final", "renewal-interrupted-send"]
)
def test_daily_sweep_owns_a_submission_that_reached_serpro_but_never_settled(
    world: SyntheticTermo, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    today = timezone.localdate()
    renewal = case.startswith("renewal")
    with FakeSerpro((accepted(expiry=today + timedelta(days=10)), accepted())) as peer:
        if renewal:
            # Given a termo in force for a connection a client uses.
            assert submit(world, peer.origin) == "sucesso"
            with tenant_context(world.tenant.pk):
                ClientProviderLink.objects.create(
                    tenant=world.tenant,
                    client=world.client,
                    connection=world.connection,
                    provider_company_ref="synthetic-renewal",
                    status="ativa",
                )
        # When the worker dies after the reply is final, or during the send,
        # before the submission's outcome is settled.
        if case.endswith("after-final"):

            def perform_then_die(ticket: FirmClaim, adapter: FirmAdapter) -> None:
                firm_perform(ticket, adapter)
                raise CrashError

            monkeypatch.setattr(authorization, "firm_perform", perform_then_die)
        else:

            def die(*_args: object) -> None:
                raise CrashError

            monkeypatch.setattr(SerproAdapter, "send", die)
        with pytest.raises(CrashError):
            submit(world, peer.origin, version=2 if renewal else 1)
        assert len(peer.requests) == (2 if case == "renewal-after-final" else 1)
    with tenant_context(world.tenant.pk):
        stuck = FirmProviderCall.objects.order_by("-authorization__submitted_at")[0]
        if case == "renewal-interrupted-send":
            assert stuck.state == "despacho_iniciado"
            # The lease the dead worker held runs out.
            FirmProviderCall.objects.filter(pk=stuck.pk).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
        else:
            assert stuck.state == "sucesso"
        assert termo_in_force(world.connection.pk, today) is renewal
    assert active_issues(world) == []
    # Then the daily sweep owns it once, even while an older termo stays in force.
    sweep(world, today)
    sweep(world, today)
    with tenant_context(world.tenant.pk):
        owned = FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
        assert [(i.reason, i.evidence_refs) for i in owned] == [
            (UNCERTAIN, [str(stuck.pk)])
        ]
        assert termo_in_force(world.connection.pk, today) is renewal
    assert firm_claim(world.tenant.pk, stuck.pk) is None


def connection_version(world: SyntheticTermo) -> int:
    with tenant_context(world.tenant.pk):
        return ProviderConnection.objects.get(pk=world.connection.pk).version


def set_connection_status(world: SyntheticTermo, to: str) -> None:
    transition_connection_status(
        world.tenant.pk,
        world.connection.pk,
        to=to,
        expected_version=connection_version(world),
    )


def use_connection(world: SyntheticTermo) -> None:
    with tenant_context(world.tenant.pk):
        ClientProviderLink.objects.create(
            tenant=world.tenant,
            client=world.client,
            connection=world.connection,
            provider_company_ref="synthetic-retry",
            status="ativa",
        )


def crash_after_final(world: SyntheticTermo, origin: str) -> None:
    """Submit once; the reply becomes final and the worker dies before settling."""
    with pytest.MonkeyPatch.context() as patch:

        def perform_then_die(ticket: FirmClaim, adapter: FirmAdapter) -> None:
            firm_perform(ticket, adapter)
            raise CrashError

        patch.setattr(authorization, "firm_perform", perform_then_die)
        with pytest.raises(CrashError):
            submit(world, origin, version=connection_version(world))


UNSENT_RETRIES = [
    ("renewal", "paused-at-claim"),
    ("renewal", "paused-at-dispatch"),
    ("first-termo", "paused-at-claim"),
    ("first-termo", "paused-at-dispatch"),
    ("renewal", "connection-paused-at-claim"),
    ("renewal", "connection-paused-at-dispatch"),
    ("renewal", "worker-died-before-dispatch"),
    ("first-termo", "worker-died-before-dispatch"),
]
UNSENT_STATE = {
    "paused-at-claim": "reservada",
    "paused-at-dispatch": "pausada",
    "connection-paused-at-claim": "reservada",
    "connection-paused-at-dispatch": "pausada",
    "worker-died-before-dispatch": "reivindicada",
}


def submit_unsent_retry(
    world: SyntheticTermo,
    origin: str,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    retry: str,
) -> None:
    """Submit a retry that is refused, or whose worker dies, before its first byte."""
    if retry == "worker-died-before-dispatch":

        def die(*_args: object) -> None:
            raise CrashError

        monkeypatch.setattr(authorization, "firm_perform", die)
        with pytest.raises(CrashError):
            submit(world, origin, version=connection_version(world))
        return

    def pause() -> None:
        if retry.startswith("connection"):
            set_connection_status(world, "pausada")
        else:
            settings.SERPRO_PAUSED = True

    if retry.endswith("claim"):

        def claim_after_pause(tenant_id: UUID, call_id: UUID) -> object:
            pause()
            return firm_claim(tenant_id, call_id)

        monkeypatch.setattr(authorization, "firm_claim", claim_after_pause)
    else:
        begin_io = firm_calls.firm_begin_io

        def begin_after_pause(ticket: FirmClaim) -> object:
            pause()
            return begin_io(ticket)

        monkeypatch.setattr(firm_calls, "firm_begin_io", begin_after_pause)
    with pytest.raises(AdmissionDeniedError):
        submit(world, origin, version=connection_version(world))


@pytest.mark.parametrize(
    ("start", "retry"), UNSENT_RETRIES, ids=[f"{s}-{r}" for s, r in UNSENT_RETRIES]
)
def test_daily_sweep_owns_an_unsettled_submission_behind_a_retry_never_sent(
    world: SyntheticTermo,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    start: str,
    retry: str,
) -> None:
    today = timezone.localdate()
    renewal = start == "renewal"
    replies = (accepted(expiry=today + timedelta(days=10)), accepted(), accepted())
    with FakeSerpro(replies) as peer:
        if renewal:
            # Given a termo in force for a connection a client uses.
            assert submit(world, peer.origin) == "sucesso"
            use_connection(world)
        # When submission A reaches SERPRO and its worker dies before settling it.
        crash_after_final(world, peer.origin)
        sends = len(peer.requests)
        # And the operator's retry B is refused, or its worker dies, before any byte.
        submit_unsent_retry(world, peer.origin, monkeypatch, settings, retry)
        assert len(peer.requests) == sends
    settings.SERPRO_PAUSED = False
    if retry.startswith("connection"):
        set_connection_status(world, "ativa")
    with tenant_context(world.tenant.pk):
        unsent, stuck = FirmProviderCall.objects.order_by(
            "-authorization__submitted_at"
        )[:2]
        assert (stuck.state, stuck.attempts) == ("sucesso", 1)
        assert (unsent.state, unsent.attempts) == (UNSENT_STATE[retry], 0)
        if retry == "worker-died-before-dispatch":
            # The lease the dead worker held runs out.
            FirmProviderCall.objects.filter(pk=unsent.pk).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
        assert termo_in_force(world.connection.pk, today) is renewal
    assert active_issues(world) == []
    # Then the daily sweep owns A once, on every day, even with an older termo in force.
    sweep(world, today)
    sweep(world, today)
    sweep(world, today + timedelta(days=1))
    with tenant_context(world.tenant.pk):
        owned = FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
        assert [(i.reason, i.evidence_refs) for i in owned] == [
            (UNCERTAIN, [str(stuck.pk)])
        ]
        assert termo_in_force(world.connection.pk, today) is renewal
    assert firm_claim(world.tenant.pk, stuck.pk) is None


@pytest.mark.parametrize("later", ["settled", "unsettled"])
def test_daily_sweep_owns_unsettled_submissions_after_the_latest_settled_one(
    world: SyntheticTermo, later: str
) -> None:
    today = timezone.localdate()
    with FakeSerpro((accepted(), accepted())) as peer:
        # Given submission A reached SERPRO and its worker died before settling it.
        crash_after_final(world, peer.origin)
        # When a later submission B is sent and settles, or also dies unsettled.
        if later == "settled":
            assert submit(world, peer.origin, version=connection_version(world)) == (
                "sucesso"
            )
        else:
            crash_after_final(world, peer.origin)
        assert len(peer.requests) == 2
    with tenant_context(world.tenant.pk):
        first, second = FirmProviderCall.objects.order_by("authorization__submitted_at")
    sweep(world, today)
    sweep(world, today)
    with tenant_context(world.tenant.pk):
        owned = [
            (i.reason, i.evidence_refs)
            for i in FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
        ]
        head = termo_head(world.connection.pk)
    if later == "settled":
        # Then B decides which termo is in force, so A's outcome opens no stale work.
        assert head is not None
        assert head.status == "aceito"
        assert owned == []
    else:
        # Then both unknown outcomes are owned by one item, once.
        assert head is None
        assert owned == [(UNCERTAIN, [str(first.pk), str(second.pk)])]


@pytest.mark.parametrize(
    "code",
    ["AcessoNegado-ICGERENCIADOR-016", "AcessoNegado-ICGERENCIADOR-021"],
    ids=["credential", "service"],
)
def test_a_platform_403_keeps_the_termo_in_force_and_holds_serpro(
    world: SyntheticTermo, code: str
) -> None:
    # Given an accepted termo in force, and a newer signed one that SERPRO answers
    # with a platform 403: the platform owns it, never the termo (A6, AXRM-045).
    with FakeSerpro((accepted(), Reply(status=403, body=denial(code)))) as peer:
        assert submit(world, peer.origin) == "sucesso"
        assert submit(world, peer.origin, version=2) == "negada"
        assert len(peer.requests) == 2
    # Then the accepted termo still governs and no firm work opens: SERPRO is held
    # for every tenant with that code's cause (AXRM-045).
    with tenant_context(world.tenant.pk):
        head = termo_head(world.connection.pk)
        assert head is not None
        assert head.status == "aceito"
        assert termo_in_force(world.connection.pk, timezone.localdate())
        assert FirmProviderCall.objects.get(state="negada").provider_code == code
        assert not FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
    hold = [
        row
        for model in django_apps.get_app_config("integrations").get_models()
        if model.__name__ == "SerproPlatformHold"
        for row in model._default_manager.values("cause", "provider_code")
    ]
    cause = "credencial_plataforma" if code.endswith("016") else "servico_nao_elegivel"
    assert hold == [{"cause": cause, "provider_code": code}]


def test_a_termo_403_whose_worker_dies_before_settling_is_owned_by_its_call(
    world: SyntheticTermo,
) -> None:
    # Given the termo's own 403 becomes final, and the worker dies before the
    # submission settles: only the firm-call hook has seen it (A6, AXRM-045).
    with FakeSerpro((Reply(status=403, body=DENIAL_020),)) as peer:
        crash_after_final(world, peer.origin)
        assert len(peer.requests) == 1
    # Then the firm issue is open already, citing only that call.
    with tenant_context(world.tenant.pk):
        refused = FirmProviderCall.objects.get(state="negada")
        owned = list(
            FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES).values_list(
                "reason", "evidence_refs"
            )
        )
    assert owned == [(PROC_MISSING, [str(refused.pk)])]


def operator_submit(world: SyntheticTermo, version: int) -> dict[str, object]:
    """Submit the scanned termo through the operator command; return what it prints."""
    stdout = io.StringIO()
    call_command(
        "serpro_authorization",
        "submit",
        "--tenant",
        str(world.tenant.pk),
        "--actor",
        str(world.actor.pk),
        "--connection",
        str(world.connection.pk),
        "--expected-version",
        str(version),
        "--document",
        str(world.document.pk),
        "--contratante",
        world.parties.contratante,
        "--firm",
        world.parties.firm,
        stdout=stdout,
    )
    printed: dict[str, object] = json.loads(stdout.getvalue())
    return printed


@pytest.mark.parametrize(
    "code",
    ["AcessoNegado-ICGERENCIADOR-099", "Erro-ICGERENCIADOR-031"],
    ids=["unknown", "provider"],
)
def test_an_unknown_or_provider_403_leaves_the_termo_and_shows_staff_its_code(
    world: SyntheticTermo, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # Given an accepted termo in force, and a newer signed one that SERPRO answers
    # with a 403 whose cause is unknown or SERPRO's own (A6, AXRM-045).
    command = import_module(
        "apps.integrations.management.commands.serpro_authorization"
    )
    with FakeSerpro((accepted(), Reply(status=403, body=denial(code)))) as peer:
        assert submit(world, peer.origin) == "sucesso"
        monkeypatch.setattr(
            command,
            "TermoSubmission",
            partial(TermoSubmission, fake_origin=peer.origin),
        )
        # When staff submit it through the operator command.
        printed = operator_submit(world, version=2)
        assert len(peer.requests) == 2
    # Then staff see the bounded code that submission recorded.
    assert printed == {"state": "negada", "status": 403, "provider_code": code}
    # And the accepted termo still governs: nothing refused it or opened termo work.
    with tenant_context(world.tenant.pk):
        head = termo_head(world.connection.pk)
        assert head is not None
        assert head.status == "aceito"
        assert termo_in_force(world.connection.pk, timezone.localdate())
        refused = FirmProviderCall.objects.get(state="negada")
    assert active_issues(world) == []
    # When the daily sweep runs, it owns the unsettled submission as uncertain.
    sweep(world, timezone.localdate())
    with tenant_context(world.tenant.pk):
        owned = [
            (i.reason, i.evidence_refs)
            for i in FirmIntegrationIssue.objects.filter(state__in=ACTIVE_STATES)
        ]
    assert owned == [(UNCERTAIN, [str(refused.pk)])]
