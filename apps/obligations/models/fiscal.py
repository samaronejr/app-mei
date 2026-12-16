"""Client fiscal identities and the immutable source revisions behind their heads."""

from typing import ClassVar

from django.db import models
from django.utils import timezone

from apps.core.models import TenantScopedModel
from apps.obligations.fiscal_origin import LABELS as ORIGIN_LABELS
from apps.obligations.fiscal_origin import current_origin


class FiscalDocument(TenantScopedModel):
    """One identity; its mutable projection is pinned to an immutable revision."""

    class ISSRetentionParty(models.TextChoices):
        """Party reported by the NFS-e; unknown is not a negative assertion."""

        NAO_RETIDO = "nao_retido", "ISS não retido"
        TOMADOR = "tomador", "ISS retido pelo tomador"
        INTERMEDIARIO = "intermediario", "ISS retido pelo intermediário"
        DESCONHECIDO = "desconhecido", "Retenção do ISS desconhecida"

    client = models.ForeignKey("clients.ClientCompany", on_delete=models.PROTECT)
    environment = models.CharField(max_length=16)
    family = models.CharField(
        max_length=24,
        choices=[
            (value, value) for value in ("nfe", "nfse_nacional", "nfse_municipal")
        ],
    )
    key_namespace = models.CharField(max_length=64)
    document_key = models.CharField(max_length=128)
    client_role = models.CharField(
        max_length=16,
        choices=[
            (value, value)
            for value in ("destinatario", "emitente", "tomador", "prestador")
        ],
    )
    counterpart_id = models.CharField(max_length=14, blank=True)
    counterpart_name = models.CharField(max_length=255, blank=True)
    issue_date = models.DateField(null=True)
    competence = models.DateField(null=True)
    municipality_incidence = models.CharField(max_length=7, blank=True)
    total = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    iss_stated = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    iss_retention_party = models.CharField(
        max_length=13,
        choices=ISSRetentionParty.choices,
        default=ISSRetentionParty.DESCONHECIDO,
        db_default=ISSRetentionParty.DESCONHECIDO,
    )
    iss_withheld_flag = models.BooleanField(null=True)
    iss_withheld_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True
    )
    current_revision = models.ForeignKey(
        "obligations.FiscalRevision",
        on_delete=models.PROTECT,
        null=True,
        related_name="+",
    )
    summary_only = models.BooleanField(default=True)
    source = models.CharField(
        max_length=24,
        choices=[
            (value, value)
            for value in ("captura", "upload_cliente", "importacao_equipe")
        ],
    )
    provider = models.CharField(max_length=32, blank=True)
    fiscal_state = models.CharField(max_length=16, default="desconhecida")
    role_verification = models.CharField(
        max_length=16,
        default="unconfirmed",
        choices=[(value, value) for value in ("unconfirmed", "confirmed", "divergent")],
    )
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)

    @property
    def current_origin(self) -> str:
        """The producer recorded on the current head (`source` is the first one)."""
        return self._current_producer[0]

    @property
    def current_origin_label(self) -> str:
        """The pt-BR label of the current head's producer."""
        return ORIGIN_LABELS[self.current_origin]

    @property
    def current_provider(self) -> str:
        """The provider proved for the current head, or empty."""
        return self._current_producer[1]

    @property
    def _current_producer(self) -> tuple[str, str]:
        revision = self.current_revision
        return current_origin(revision.provenance if revision else None)

    class Meta(TenantScopedModel.Meta):
        """Tenant-led identity and period lookup."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["tenant", "client", "id"], name="fiscaldocument_scope_id_uniq"
            ),
            models.UniqueConstraint(
                fields=[
                    "tenant",
                    "client",
                    "environment",
                    "family",
                    "key_namespace",
                    "document_key",
                ],
                name="fiscaldocument_identity_uniq",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["tenant", "client", "competence"],
                name="fiscaldocument_period_idx",
            ),
        ]


class FiscalRevision(TenantScopedModel):
    """One provider snapshot; corrections append rather than rewriting evidence."""

    client = models.ForeignKey("clients.ClientCompany", on_delete=models.PROTECT)
    document = models.ForeignKey(
        FiscalDocument, on_delete=models.PROTECT, related_name="revisions"
    )
    source_namespace = models.CharField(max_length=64)
    provider_version = models.CharField(max_length=64)
    semantic_digest = models.CharField(max_length=64)
    fiscal_state = models.CharField(
        max_length=16,
        choices=[
            (value, value)
            for value in (
                "autorizada",
                "cancelada",
                "substituida",
                "denegada",
                "desconhecida",
            )
        ],
    )
    source_effective_at = models.DateTimeField(null=True)
    observed_at = models.DateTimeField(default=timezone.now)
    replacement_key = models.CharField(max_length=128, blank=True)
    receipt_ref = models.CharField(max_length=128, blank=True)
    provenance = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=1)

    class Meta(TenantScopedModel.Meta):
        """A source version belongs to one client and fiscal identity."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["tenant", "client", "id"], name="fiscalrevision_scope_id_uniq"
            ),
            models.UniqueConstraint(
                fields=[
                    "tenant",
                    "client",
                    "document",
                    "source_namespace",
                    "provider_version",
                ],
                name="fiscalrevision_source_version_uniq",
            ),
            models.UniqueConstraint(
                fields=["tenant", "client", "document", "id"],
                name="fiscalrevision_document_id_uniq",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["tenant", "client", "document"], name="fiscalrevision_doc_idx"
            ),
        ]


class RevisionArtifact(TenantScopedModel):
    """An immutable association of retained vault bytes with a fiscal snapshot."""

    client = models.ForeignKey("clients.ClientCompany", on_delete=models.PROTECT)
    revision = models.ForeignKey(
        FiscalRevision, on_delete=models.PROTECT, related_name="artifacts"
    )
    role = models.CharField(
        max_length=16,
        choices=[
            (value, value) for value in ("resumo", "xml_original", "xml_cce", "pdf")
        ],
    )
    document = models.ForeignKey(
        "obligations.Document",
        on_delete=models.PROTECT,
        related_name="fiscal_artifacts",
    )
    version = models.PositiveIntegerField(default=1)

    class Meta(TenantScopedModel.Meta):
        """Retained bytes are unique within an exact revision and role."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["tenant", "client", "id"], name="revisionartifact_scope_id_uniq"
            ),
            models.UniqueConstraint(
                fields=["tenant", "client", "revision", "role", "document"],
                name="revisionartifact_bytes_uniq",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["tenant", "client", "revision"], name="revisionartifact_rev_idx"
            ),
        ]


class FiscalAuthorizationHold(TenantScopedModel):
    """One review case for a verified day its source version never recorded.

    The day is held for staff review instead of dating the revision, whose day,
    deadline and head stay unchanged. Every exact original offered for the day is
    a `FiscalHoldMember`, never a `RevisionArtifact`; the case-level
    resolution releases them together, once (ruling R4). A genuinely new source
    version establishes the day normally.
    """

    client = models.ForeignKey("clients.ClientCompany", on_delete=models.PROTECT)
    revision = models.ForeignKey(
        FiscalRevision, on_delete=models.PROTECT, related_name="authorization_holds"
    )
    offered_on = models.DateField()
    held_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    # Empty while open; set once, when staff resolve the case.
    resolution = models.CharField(max_length=16, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    version = models.PositiveIntegerField(default=1)

    class Meta(TenantScopedModel.Meta):
        """At most one open case per revision."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["tenant", "client", "id"],
                name="fiscalauthorizationhold_scope_id_uniq",
            ),
            models.UniqueConstraint(
                fields=["tenant", "client", "revision"],
                condition=models.Q(resolution=""),
                name="fiscalauthorizationhold_one_open",
            ),
        ]


class FiscalHoldMember(TenantScopedModel):
    """An exact original retained, unaccepted, by one review case (ruling R4).

    Immutable: no runtime update or delete rebinds or releases it. While its case
    is open, the original survives an otherwise eligible purge.
    """

    client = models.ForeignKey("clients.ClientCompany", on_delete=models.PROTECT)
    hold = models.ForeignKey(
        FiscalAuthorizationHold, on_delete=models.PROTECT, related_name="members"
    )
    document = models.ForeignKey(
        "obligations.Document",
        on_delete=models.PROTECT,
        related_name="fiscal_authorization_holds",
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta(TenantScopedModel.Meta):
        """One membership per exact original and case."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["tenant", "client", "id"],
                name="fiscalholdmember_scope_id_uniq",
            ),
            models.UniqueConstraint(
                fields=["tenant", "client", "hold", "document"],
                name="fiscalholdmember_original_uniq",
            ),
        ]


class FiscalEffectiveChange(TenantScopedModel):
    """One committed transition; the same input pair can recur in the sequence."""

    client = models.ForeignKey("clients.ClientCompany", on_delete=models.PROTECT)
    document = models.ForeignKey(FiscalDocument, on_delete=models.PROTECT)
    revision = models.ForeignKey(FiscalRevision, null=True, on_delete=models.PROTECT)
    review = models.ForeignKey(
        "cycles.FiscalDocumentReview", null=True, on_delete=models.PROTECT
    )
    sequence = models.PositiveBigIntegerField()
    cause = models.CharField(max_length=16)
    old_material = models.CharField(max_length=64)
    new_material = models.CharField(max_length=64)
    old_working_date = models.DateField(null=True)
    new_working_date = models.DateField(null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta(TenantScopedModel.Meta):
        """The locked identity owns its sequence, not a particular source."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["tenant", "client", "document", "sequence"],
                name="fiscalchange_sequence_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(sequence__gt=0)
                & ~models.Q(old_material=models.F("new_material")),
                name="fiscalchange_transition",
            ),
            models.CheckConstraint(
                condition=models.Q(cause="incident")
                | models.Q(
                    cause__in=["head", "terminal", "artifact", "review"],
                    revision__isnull=False,
                ),
                name="fiscalchange_lineage",
            ),
        ]
