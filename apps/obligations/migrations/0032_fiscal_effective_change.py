"""Private, append-only history of effective fiscal changes."""

from django.apps import registry as app_registry
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.exceptions import IrreversibleError
from django.db.utils import OperationalError
from django.utils import timezone

from apps.audit.appendonly import append_only_reverse_sql, append_only_sql
from apps.core.identifiers import uuid7
from apps.core.migrations._composite_fk import (
    add_client_composite_fk,
    add_tenant_composite_fk,
)
from apps.core.migrations._operations import (
    DenyPortalAccess,
    EnablePortalClientRLS,
    EnableRLS,
)

NAME = "FiscalEffectiveChange"
TABLE = "obligations_fiscaleffectivechange"


def protect_history(
    _apps: app_registry.Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Exclude concurrent first writers until the reverse transaction ends."""
    connection = schema_editor.connection
    # Dropping the FKs also locks their parents. Fence those here so an active
    # register or hold writer refuses the reverse instead of blocking mid-DDL.
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "LOCK TABLE obligations_fiscaleffectivechange, "
                "obligations_fiscalrevision, obligations_fiscaldocument, "
                "cycles_fiscaldocumentreview, clients_clientcompany, tenants_tenant "
                "IN ACCESS EXCLUSIVE MODE NOWAIT"
            )
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", None) != "55P03":
            raise
        message = "Fiscal change tables are in use; quiesce and retry."
        raise IrreversibleError(message) from error
    with connection.cursor() as cursor:
        # CROSS_TENANT_OK: any firm's history forbids dropping this table.
        cursor.execute("SELECT 1 FROM obligations_fiscaleffectivechange LIMIT 1")
        if cursor.fetchone() is not None:
            message = "Fiscal change history exists; use forward repair."
            raise IrreversibleError(message)


class Migration(migrations.Migration):
    dependencies = [
        ("obligations", "0031_merge_a1"),
        ("cycles", "0023_fiscal_document_review"),
    ]
    operations = [
        migrations.CreateModel(
            name=NAME,
            fields=[
                (
                    "id",
                    models.UUIDField(
                        primary_key=True, default=uuid7, editable=False, serialize=False
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        "tenants.tenant",
                        on_delete=models.PROTECT,
                        verbose_name="tenant",
                    ),
                ),
                (
                    "client",
                    models.ForeignKey(
                        "clients.clientcompany", on_delete=models.PROTECT
                    ),
                ),
                (
                    "document",
                    models.ForeignKey(
                        "obligations.fiscaldocument", on_delete=models.PROTECT
                    ),
                ),
                (
                    "revision",
                    models.ForeignKey(
                        "obligations.fiscalrevision",
                        null=True,
                        on_delete=models.PROTECT,
                    ),
                ),
                (
                    "review",
                    models.ForeignKey(
                        "cycles.fiscaldocumentreview",
                        null=True,
                        on_delete=models.PROTECT,
                    ),
                ),
                ("sequence", models.PositiveBigIntegerField()),
                ("cause", models.CharField(max_length=16)),
                ("old_material", models.CharField(max_length=64)),
                ("new_material", models.CharField(max_length=64)),
                ("old_working_date", models.DateField(null=True)),
                ("new_working_date", models.DateField(null=True)),
                ("created_at", models.DateTimeField(default=timezone.now)),
            ],
            options={
                "abstract": False,
                "base_manager_name": "all_objects",
                "default_manager_name": "objects",
                "constraints": [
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
                ],
            },
            managers=[("all_objects", models.Manager()), ("objects", models.Manager())],
        ),
        EnableRLS(NAME),
        EnablePortalClientRLS(NAME),
        DenyPortalAccess(NAME),
        add_tenant_composite_fk(
            table=TABLE,
            column="client_id",
            parent_table="clients_clientcompany",
            constraint="fiscalchange_client_pair_fk",
            on_delete="RESTRICT",
        ),
        *[
            add_client_composite_fk(
                table=TABLE,
                column=column,
                parent_table=parent,
                constraint=f"fiscalchange_{column}_scope_fk",
                on_delete="RESTRICT",
            )
            for column, parent in (
                ("document_id", "obligations_fiscaldocument"),
                ("revision_id", "obligations_fiscalrevision"),
                ("review_id", "cycles_fiscaldocumentreview"),
            )
        ],
        migrations.RunSQL(
            """
            ALTER TABLE obligations_fiscaleffectivechange
                ADD CONSTRAINT fiscalchange_exact_revision_fk
                FOREIGN KEY (tenant_id, client_id, document_id, revision_id)
                REFERENCES obligations_fiscalrevision
                    (tenant_id, client_id, document_id, id) ON DELETE RESTRICT;
            """,
            """
            ALTER TABLE obligations_fiscaleffectivechange
                DROP CONSTRAINT fiscalchange_exact_revision_fk;
            """,
        ),
        migrations.RunSQL(append_only_sql(TABLE), append_only_reverse_sql(TABLE)),
        migrations.RunPython(migrations.RunPython.noop, protect_history),
    ]
