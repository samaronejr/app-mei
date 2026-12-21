"""Forms carry exact selections and optimistic revisions, never arbitrary JSON."""

from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID

from django import forms
from django.utils import timezone

from apps.clients.models import ClientContact
from apps.core.flags import tenant_has
from apps.cycles.effects.build import FISCAL_EFFECTS, NFE_KEY_LENGTH
from apps.cycles.effects.inputs import MoneyBinding, ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import (
    ClientPublication,
    EvidenceLink,
    EvidenceRequest,
    ExtractedField,
    PublicationState,
    ServiceCycle,
)
from apps.obligations.fiscal_dates import CienciaDates
from apps.obligations.models import (
    FiscalDocument,
    ObservationKind,
    ObservationSourceKind,
    ObservationVerificationStatus,
    SourceObservation,
)

ACTION_LABELS = {
    ActionKind.CLIENT_PUBLICATION: "Publicar documentos para o cliente",
    ActionKind.EMAIL_NOTICE: "Enviar e-mail",
    ActionKind.CYCLE_COMPLETION: "Concluir ciclo",
    ActionKind.REQUEST_WAIVER: "Dispensar solicitação",
}
OBSERVATION_KIND_LABELS: dict[str, str] = {
    ObservationKind.PAYMENT: "Pagamento",
    ObservationKind.FILING: "Entrega",
    ObservationKind.GUIDE_ISSUED: "Emissão de guia",
    ObservationKind.CALENDAR_SCHEDULED: "Vencimento no calendário",
}
OBSERVATION_SOURCE_LABELS: dict[str, str] = {
    ObservationSourceKind.OFFICIAL_API: "Consulta oficial",
    ObservationSourceKind.OFFICIAL_FILE_IMPORT: "Arquivo de fonte oficial",
    ObservationSourceKind.CLIENT_SUBMITTED: "Enviado pelo cliente",
    ObservationSourceKind.STAFF_RECORDED: "Registrado pela equipe",
    ObservationSourceKind.DETERMINISTIC_RULE: "Regra determinística",
    ObservationSourceKind.AI_INFERENCE: "Sugestão de IA",
    ObservationSourceKind.LEGACY_STATUS: "Registro anterior",
}
OBSERVATION_STATUS_LABELS: dict[str, str] = {
    ObservationVerificationStatus.VERIFIED: "Verificado pela fonte",
    ObservationVerificationStatus.PENDING_REVIEW: "Aguardando revisão",
    ObservationVerificationStatus.UNKNOWN: "Sem verificação",
    ObservationVerificationStatus.UNSUPPORTED: "Sem suporte da fonte",
    ObservationVerificationStatus.STALE: "Desatualizado",
    ObservationVerificationStatus.REFRESH_FAILED: "Atualização não concluída",
    ObservationVerificationStatus.UNAUTHORIZED: "Sem autorização",
    ObservationVerificationStatus.NOT_APPLICABLE: "Não aplicável",
}


def observation_status_label(source: str, status: str) -> str:
    """Never present a manual assertion as an official verification."""
    if status == ObservationVerificationStatus.VERIFIED and source not in {
        ObservationSourceKind.OFFICIAL_API,
        ObservationSourceKind.OFFICIAL_FILE_IMPORT,
    }:
        return "Registro não oficial"
    return OBSERVATION_STATUS_LABELS.get(status, status)


class ProposalForm(forms.Form):
    """Select real client-scoped records before showing their frozen effect."""

    fiscal_fields = ("provider_link_id", "fiscal_documents")
    fiscal_links: tuple[tuple[str, str, str], ...] = ()

    expected_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    previous_id = forms.UUIDField(required=False, widget=forms.HiddenInput)
    previous_version = forms.IntegerField(required=False, widget=forms.HiddenInput)
    action_kind = forms.ChoiceField(label="Ação", choices=tuple(ACTION_LABELS.items()))
    step_key = forms.SlugField(label="Etapa", max_length=64, initial="manual")
    occurrence = forms.IntegerField(label="Ocorrência", min_value=1, initial=1)
    completion_state = forms.ChoiceField(
        label="Resultado para conclusão do ciclo",
        choices=[
            ("concluido", "Concluir ciclo"),
            ("encerrado_com_pendencias", "Encerrar com pendências justificadas"),
        ],
        initial="concluido",
        required=False,
    )
    supersedes_publication_id = forms.ChoiceField(
        label="Publicação anterior revisada",
        required=False,
        help_text=(
            "Selecione apenas ao publicar uma revisão. "
            "Os recebimentos antigos ficam preservados."
        ),
    )
    recipients = forms.MultipleChoiceField(
        label="Destinatários", required=False, widget=forms.CheckboxSelectMultiple
    )
    document_links = forms.MultipleChoiceField(
        label="Documentos", required=False, widget=forms.CheckboxSelectMultiple
    )
    provider_link_id = forms.ChoiceField(
        label="Vínculo Focus para ciência", required=False
    )
    fiscal_documents = forms.MultipleChoiceField(
        label="NF-e recebidas (resumos)",
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text=(
            "Selecione até 100 chaves. A validade termina no primeiro prazo "
            "selecionado ou em até 72 h. Outra pessoa deverá aprovar o lote exato."
        ),
    )
    evidence_requests = forms.MultipleChoiceField(
        label="Solicitações de evidência",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    period_summary = forms.BooleanField(
        label="Publicar resumo fiscal do período",
        required=False,
        help_text=(
            "Somente para publicação no portal. Se os dados fiscais mudarem, "
            "será necessária uma nova aprovação. A solicitação continua interna."
        ),
    )
    observations = forms.MultipleChoiceField(
        label="Observações de fonte",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    money = forms.MultipleChoiceField(
        label="Valores extraídos",
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Valores em BRL, escala 2, arredondamento ROUND_HALF_UP.",
    )
    subject = forms.CharField(label="Assunto", max_length=255, required=False)
    body = forms.CharField(
        label="Mensagem completa",
        widget=forms.Textarea,
        max_length=10000,
        required=False,
        help_text="Este texto será congelado, sem regeneração na aprovação.",
    )
    reason = forms.CharField(
        label="Motivo ou resultado pretendido",
        widget=forms.Textarea,
        max_length=2000,
        required=False,
    )
    not_before = forms.DateTimeField(
        label="Executar somente a partir de",
        required=False,
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        input_formats=["%Y-%m-%dT%H:%M"],
    )
    expires_at = forms.DateTimeField(
        label="Validade da aprovação",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        input_formats=["%Y-%m-%dT%H:%M"],
        help_text=(
            "Horário de São Paulo. A aprovação expira mesmo sem mudança de dados."
        ),
    )

    def set_choices(self, cycle: ServiceCycle, preferred_link: str = "") -> None:
        """Constrain selections to this already-authorized cycle and client."""
        self._set_fiscal_choices(cycle, preferred_link)
        if not tenant_has(cycle.tenant_id, "document_capture"):
            del self.fields["period_summary"]
        cast("forms.ChoiceField", self.fields["supersedes_publication_id"]).choices = [
            ("", "Sem publicação anterior"),
            *[
                (str(row.pk), row.title)
                for row in ClientPublication.objects.filter(
                    cycle=cycle,
                    state=PublicationState.PUBLISHED,
                    revisions__isnull=True,
                ).order_by("-published_at", "pk")
            ],
        ]
        cast("forms.MultipleChoiceField", self.fields["recipients"]).choices = [
            (str(row.pk), f"{row.name} · {row.email}")
            for row in ClientContact.objects.filter(client_id=cycle.client_id).order_by(
                "name", "pk"
            )
        ]
        links = list(
            EvidenceLink.objects.filter(request__cycle=cycle)
            .select_related("document")
            .order_by("pk")
        )
        cast("forms.MultipleChoiceField", self.fields["document_links"]).choices = [
            (
                str(row.pk),
                (
                    f"{row.document.original_filename} · "
                    f"{row.get_review_decision_display()}"
                ),
            )
            for row in links
        ]
        cast("forms.MultipleChoiceField", self.fields["evidence_requests"]).choices = [
            (str(row.pk), f"{row.title} · {row.get_state_display()}")
            for row in EvidenceRequest.objects.filter(cycle=cycle).order_by("pk")
        ]
        cast("forms.MultipleChoiceField", self.fields["observations"]).choices = [
            (
                str(row.pk),
                (
                    f"{OBSERVATION_KIND_LABELS[row.kind]} · "
                    f"{OBSERVATION_SOURCE_LABELS[row.source_kind]} · "
                    + observation_status_label(row.source_kind, row.verification_status)
                    + f" · {timezone.localtime(row.observed_at):%d/%m/%Y %H:%M}"
                ),
            )
            for row in SourceObservation.objects.filter(
                client_id=cycle.client_id, period=cycle.period_start
            ).order_by("-observed_at", "pk")
        ]
        amounts = set(
            ExtractedField.objects.filter(
                document_id__in={row.document_id for row in links},
                name__in=["valor_total", "valor_servico"],
            ).values_list("document_id", "name")
        )
        cast("forms.MultipleChoiceField", self.fields["money"]).choices = [
            (f"{link.pk}:{name}", f"{link.document.original_filename} · {name}")
            for link in links
            for name in ("valor_total", "valor_servico")
            if (link.document_id, name) in amounts
        ]
        for field in self.fields.values():
            if not isinstance(
                field.widget,
                (forms.CheckboxSelectMultiple, forms.HiddenInput, forms.CheckboxInput),
            ):
                field.widget.attrs["class"] = "ui-field-input"

    def _set_fiscal_choices(self, cycle: ServiceCycle, preferred_link: str) -> None:
        self.expired_fiscal_documents: list[tuple[str, date]] = []
        self._fiscal_ends: dict[str, datetime] = {}
        kind = ActionKind.FISCAL_MANIFESTATION
        effect = FISCAL_EFFECTS.get(kind)
        if self["action_kind"].value() != kind or effect is None:
            return
        now = timezone.now()
        self.fiscal_links = links = effect.link_choices(cycle, now)
        if not links:
            return
        cast("forms.ChoiceField", self.fields["action_kind"]).choices = [
            (kind, "Registrar ciencia (lote)")
        ]
        cast("forms.ChoiceField", self.fields["provider_link_id"]).choices = [
            ("", "Selecione o vínculo"),
            *((pk, label) for pk, label, _ in links),
        ]
        if self.is_bound:
            chosen = self.data.get("provider_link_id")
        else:
            chosen = preferred_link or self.initial.get("provider_link_id")
            if not chosen and len(links) == 1:
                chosen = links[0][0]
            self.initial["provider_link_id"] = chosen
        environment = next((env for pk, _, env in links if pk == chosen), None)
        options: list[tuple[str, str]] = []
        rows = (
            FiscalDocument.objects.filter(
                client_id=cycle.client_id,
                family="nfe",
                key_namespace="sefaz",
                client_role="destinatario",
                summary_only=True,
                source="captura",
                provider="focus",
                fiscal_state="autorizada",
                issue_date__range=(cycle.period_start, cycle.period_end),
                environment=environment,
                current_revision__source_namespace="focus:nfe_recebidas",
            )
            .select_related("current_revision")
            .order_by("document_key")
        )
        for row in rows if environment is not None else ():
            dates = CienciaDates.from_document(row)
            chave = row.document_key
            if (
                dates is None
                or row.current_provider != "focus"
                or len(chave) != NFE_KEY_LENGTH
                or not chave.isascii()
                or not chave.isalnum()
            ):
                continue
            if now >= dates.admission_end:
                self.expired_fiscal_documents.append((chave, dates.admission_deadline))
                continue
            self._fiscal_ends[str(row.pk)] = dates.admission_end
            amount = "Valor não informado" if row.total is None else f"{row.total} BRL"
            label = (
                f"{chave} · {row.counterpart_name} · {row.counterpart_id} · "
                f"{amount} · {row.issue_date:%d/%m/%Y} · {row.environment} · "
                f"Ciência · Último dia: {dates.admission_deadline:%d/%m/%Y}"
            )
            options.append((str(row.pk), label))
        cast(
            "forms.MultipleChoiceField", self.fields["fiscal_documents"]
        ).choices = options
        if not self.is_bound:
            expiry = now + timedelta(hours=72)
            for pk in self["fiscal_documents"].value() or ():
                expiry = min(expiry, self._fiscal_ends.get(pk, expiry))
            self.initial["expires_at"] = timezone.localtime(expiry).strftime(
                "%Y-%m-%dT%H:%M"
            )

    def clean(self) -> dict[str, object]:
        """Reject an unavailable opt-in rather than publishing without its fence."""
        data = super().clean() or {}
        if self.data.get("period_summary") and "period_summary" not in self.fields:
            msg = "O resumo fiscal não está disponível para esta empresa."
            raise forms.ValidationError(msg)
        return data

    def draft(self) -> ProposalDraft:
        """Return typed ids and rendered text after Django has validated the form."""
        data = self.cleaned_data
        money = []
        for value in data["money"]:
            link, name = value.split(":", 1)
            money.append(MoneyBinding(UUID(link), name))
        selected = data["fiscal_documents"]
        expiry = min([data["expires_at"], *(self._fiscal_ends[pk] for pk in selected)])
        return ProposalDraft(
            ProposalInput(
                action_kind=ActionKind(data["action_kind"]),
                period_summary=data.get("period_summary", False),
                step_key=data["step_key"],
                occurrence=data["occurrence"],
                recipient_ids=tuple(UUID(value) for value in data["recipients"]),
                document_link_ids=tuple(
                    UUID(value) for value in data["document_links"]
                ),
                fiscal_document_ids=tuple(UUID(pk) for pk in selected),
                provider_link_id=(
                    UUID(data["provider_link_id"]) if data["provider_link_id"] else None
                ),
                evidence_request_ids=tuple(
                    UUID(value) for value in data["evidence_requests"]
                ),
                observation_ids=tuple(UUID(value) for value in data["observations"]),
                money=tuple(money),
                subject=data["subject"],
                body=data["body"],
                reason=data["reason"],
                completion_state=data["completion_state"] or "concluido",
                supersedes_publication_id=(
                    UUID(data["supersedes_publication_id"])
                    if data["supersedes_publication_id"]
                    else None
                ),
            ),
            expiry,
            not_before=data["not_before"],
            previous_id=data["previous_id"],
            previous_version=data["previous_version"],
        )


class DecisionForm(forms.Form):
    """Carry the version the approver actually saw."""

    expected_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    action = forms.ChoiceField(
        choices=[
            ("approve", "approve"),
            ("reject", "reject"),
            ("cancel", "cancel"),
            ("revalidate", "revalidate"),
            ("execute", "execute"),
        ]
    )
    reason = forms.CharField(max_length=2000, required=False)
    self_approval_acknowledged = forms.BooleanField(required=False)


class ApprovalPolicyForm(forms.Form):
    """An explicit acknowledgment, never an implicit default for a small firm."""

    expected_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    allow_self_approval = forms.BooleanField(
        label="Permitir autoaprovação quando houver uma única pessoa ativa",
        required=False,
    )
    acknowledged = forms.BooleanField(
        label="Entendo que a mesma pessoa poderá propor e aprovar os efeitos",
        required=False,
    )
    quorum = forms.IntegerField(
        label="Aprovações necessárias",
        min_value=1,
        initial=1,
        widget=forms.NumberInput(attrs={"class": "ui-field-input"}),
    )
