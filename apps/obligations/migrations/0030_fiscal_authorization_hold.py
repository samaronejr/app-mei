"""AXRM-022 22-05 i(b): authorization evidence held for staff review.

A verified day offered at an immutable source version that recorded none opens one
review case per revision; every exact original offered for that day is an immutable
member of it (ruling R4). Open membership and document purge claims fence each other
under the client lock, and a resolved case never reopens. The reverse takes both
tables before its first emptiness read and refuses while any case or member exists
(ruling R6).
"""

from typing import Any

import django.db.models.deletion
import django.db.models.manager
import django.utils.timezone
from django.apps import registry as app_registry
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.exceptions import IrreversibleError
from django.db.utils import OperationalError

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

CASE = "FiscalAuthorizationHold"
MEMBER = "FiscalHoldMember"
CASE_TABLE = "obligations_fiscalauthorizationhold"
MEMBER_TABLE = "obligations_fiscalholdmember"
# PostgreSQL 16 LOCK ... NOWAIT: a lock that cannot be granted at once is 55P03.
LOCK_NOT_AVAILABLE = "55P03"


def refuse_reverse_while_held(
    apps: app_registry.Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Fence both tables, then refuse while any held evidence exists (ruling R6).

    ACCESS EXCLUSIVE NOWAIT on the case and then the member table, on the schema
    editor's connection: the migration's transaction holds both through the
    remaining reverse DDL, so no first writer commits after the emptiness read. A
    lock that cannot be granted at once proves neither rows nor a writer (a reader
    conflicts too) and is refused as busy; any other failure propagates.
    """
    connection = schema_editor.connection
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f'LOCK TABLE "{CASE_TABLE}", "{MEMBER_TABLE}" '
                "IN ACCESS EXCLUSIVE MODE NOWAIT"
            )
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", None) != LOCK_NOT_AVAILABLE:
            raise
        message = "Fiscal authorization hold tables are in use; quiesce and retry."
        raise IrreversibleError(message) from error
    # CROSS_TENANT_OK: rollback is refused for evidence held in any firm's register,
    # resolved cases included.
    if any(
        apps.get_model("obligations", name)
        ._base_manager.using(connection.alias)
        .exists()
        for name in (CASE, MEMBER)
    ):
        message = "Fiscal authorization holds exist; use forward repair."
        raise IrreversibleError(message)


def _identity() -> tuple[str, models.Field[Any, Any]]:
    return (
        "id",
        models.UUIDField(
            default=uuid7, editable=False, primary_key=True, serialize=False
        ),
    )


def _scope() -> list[tuple[str, models.Field[Any, Any]]]:
    return [
        (
            "client",
            models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                to="clients.clientcompany",
            ),
        ),
        (
            "tenant",
            models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                to="tenants.tenant",
                verbose_name="tenant",
            ),
        ),
    ]


def _managers() -> list[tuple[str, models.Manager[Any]]]:
    return [
        ("all_objects", django.db.models.manager.Manager()),
        ("objects", django.db.models.manager.Manager()),
    ]


CASE_FIELDS: list[tuple[str, models.Field[Any, Any]]] = [
    _identity(),
    ("offered_on", models.DateField()),
    ("resolution", models.CharField(blank=True, default="", max_length=16)),
    ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
    ("version", models.PositiveIntegerField(default=1)),
    (
        "held_by",
        models.ForeignKey(
            blank=True,
            null=True,
            on_delete=django.db.models.deletion.PROTECT,
            related_name="+",
            to=settings.AUTH_USER_MODEL,
        ),
    ),
    (
        "revision",
        models.ForeignKey(
            on_delete=django.db.models.deletion.PROTECT,
            related_name="authorization_holds",
            to="obligations.fiscalrevision",
        ),
    ),
    *_scope(),
]

MEMBER_FIELDS: list[tuple[str, models.Field[Any, Any]]] = [
    _identity(),
    ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
    (
        "document",
        models.ForeignKey(
            on_delete=django.db.models.deletion.PROTECT,
            related_name="fiscal_authorization_holds",
            to="obligations.document",
        ),
    ),
    (
        "hold",
        models.ForeignKey(
            on_delete=django.db.models.deletion.PROTECT,
            related_name="members",
            to="obligations.fiscalauthorizationhold",
        ),
    ),
    *_scope(),
]

# Append-only, as in ops/sql/roles.sql and tests/conftest.py: no binding is ever
# updated and no row deleted; only a case's resolution (and its version) is set.
GRANTS_SQL = (
    f"REVOKE ALL ON {CASE_TABLE} FROM app_runtime; "
    f"GRANT SELECT, INSERT ON {CASE_TABLE} TO app_runtime; "
    f"GRANT UPDATE (resolution, version) ON {CASE_TABLE} TO app_runtime; "
    f"REVOKE ALL ON {MEMBER_TABLE} FROM app_runtime; "
    f"GRANT SELECT, INSERT ON {MEMBER_TABLE} TO app_runtime;"
)
REVOKE_SQL = (
    f"REVOKE ALL ON {CASE_TABLE} FROM app_runtime; "
    f"REVOKE ALL ON {MEMBER_TABLE} FROM app_runtime;"
)

FENCE_SQL = """
CREATE FUNCTION obligations_fiscal_hold_final() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.resolution <> '' AND NEW.resolution IS DISTINCT FROM OLD.resolution THEN
        RAISE EXCEPTION 'fiscal authorization hold resolution is final'
            USING ERRCODE='insufficient_privilege';
    END IF;
    RETURN NEW;
END; $$;
CREATE TRIGGER fiscalauthorizationhold_final BEFORE UPDATE OF resolution
ON obligations_fiscalauthorizationhold FOR EACH ROW
EXECUTE FUNCTION obligations_fiscal_hold_final();

-- Both sides of the client fence borrow their owner's rights, with fully qualified
-- tables and an empty search_path, after native RLS has checked the new row. Each
-- takes the client row first, so a member and a document purge claim for the same
-- original cannot both commit, whichever writer arrives first.
CREATE FUNCTION obligations_fiscal_hold_admission() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
    PERFORM id FROM public.clients_clientcompany
     WHERE tenant_id=NEW.tenant_id AND id=NEW.client_id FOR NO KEY UPDATE;
    IF EXISTS (SELECT 1 FROM public.obligations_document
        WHERE tenant_id=NEW.tenant_id AND client_id=NEW.client_id
          AND id=NEW.document_id AND purged_at IS NOT NULL)
        OR EXISTS (SELECT 1 FROM public.cycles_contentpurgeclaim
        WHERE tenant_id=NEW.tenant_id AND client_id=NEW.client_id
          AND content_kind='document' AND content_id=NEW.document_id)
    THEN
        RAISE EXCEPTION 'held original content is no longer available'
            USING ERRCODE='check_violation',
            CONSTRAINT='fiscalholdmember_retained_original';
    END IF;
    IF EXISTS (SELECT 1 FROM public.obligations_fiscalholdmember m
        JOIN public.obligations_fiscalauthorizationhold h
          ON h.tenant_id=m.tenant_id AND h.client_id=m.client_id AND h.id=m.hold_id
        JOIN public.obligations_fiscalauthorizationhold t
          ON t.tenant_id=NEW.tenant_id AND t.client_id=NEW.client_id AND t.id=NEW.hold_id
        WHERE m.tenant_id=NEW.tenant_id AND m.client_id=NEW.client_id
          AND m.document_id=NEW.document_id AND m.id<>NEW.id
          AND h.revision_id=t.revision_id)
    THEN
        RAISE EXCEPTION 'original already held for this fiscal revision'
            USING ERRCODE='unique_violation',
            CONSTRAINT='fiscalholdmember_revision_original';
    END IF;
    RETURN NEW;
END; $$;
REVOKE ALL ON FUNCTION obligations_fiscal_hold_admission() FROM PUBLIC;
CREATE TRIGGER fiscalholdmember_admission AFTER INSERT
ON obligations_fiscalholdmember FOR EACH ROW
EXECUTE FUNCTION obligations_fiscal_hold_admission();

CREATE FUNCTION obligations_fiscal_hold_claim() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
    IF NEW.content_kind='document' THEN
        PERFORM id FROM public.clients_clientcompany
         WHERE tenant_id=NEW.tenant_id AND id=NEW.client_id FOR NO KEY UPDATE;
        IF EXISTS (SELECT 1 FROM public.obligations_fiscalholdmember m
            JOIN public.obligations_fiscalauthorizationhold h
              ON h.tenant_id=m.tenant_id AND h.client_id=m.client_id AND h.id=m.hold_id
            WHERE m.tenant_id=NEW.tenant_id AND m.client_id=NEW.client_id
              AND m.document_id=NEW.content_id AND h.resolution='')
        THEN
            RAISE EXCEPTION 'fiscal authorization evidence is held for review'
                USING ERRCODE='check_violation',
                CONSTRAINT='fiscalholdmember_purge_fence';
        END IF;
    END IF;
    RETURN NEW;
END; $$;
REVOKE ALL ON FUNCTION obligations_fiscal_hold_claim() FROM PUBLIC;
CREATE TRIGGER contentpurge_fiscal_hold AFTER INSERT ON cycles_contentpurgeclaim
FOR EACH ROW EXECUTE FUNCTION obligations_fiscal_hold_claim();
"""

FENCE_REVERSE_SQL = """
DROP TRIGGER contentpurge_fiscal_hold ON cycles_contentpurgeclaim;
DROP FUNCTION obligations_fiscal_hold_claim();
DROP TRIGGER fiscalholdmember_admission
ON obligations_fiscalholdmember;
DROP FUNCTION obligations_fiscal_hold_admission();
DROP TRIGGER fiscalauthorizationhold_final ON obligations_fiscalauthorizationhold;
DROP FUNCTION obligations_fiscal_hold_final();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clients", "0015_import_batches_and_versions"),
        ("cycles", "0014_retention_claim_scope"),
        ("obligations", "0029_fiscal_register"),
        ("tenants", "0015_provider_usage_metrics"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name=CASE,
            fields=CASE_FIELDS,
            options={
                "abstract": False,
                "base_manager_name": "all_objects",
                "default_manager_name": "objects",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("tenant", "client", "id"),
                        name="fiscalauthorizationhold_scope_id_uniq",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("resolution", "")),
                        fields=("tenant", "client", "revision"),
                        name="fiscalauthorizationhold_one_open",
                    ),
                ],
            },
            managers=_managers(),
        ),
        migrations.CreateModel(
            name=MEMBER,
            fields=MEMBER_FIELDS,
            options={
                "abstract": False,
                "base_manager_name": "all_objects",
                "default_manager_name": "objects",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("tenant", "client", "id"),
                        name="fiscalholdmember_scope_id_uniq",
                    ),
                    models.UniqueConstraint(
                        fields=("tenant", "client", "hold", "document"),
                        name="fiscalholdmember_original_uniq",
                    ),
                ],
            },
            managers=_managers(),
        ),
        *[
            operation
            for model in (CASE, MEMBER)
            for operation in (
                EnableRLS(model),
                EnablePortalClientRLS(model),
                DenyPortalAccess(model),
            )
        ],
        # RESTRICT (the models' PROTECT): no parent cleanup can cascade evidence away.
        *[
            add_tenant_composite_fk(
                table=table,
                column="client_id",
                parent_table="clients_clientcompany",
                constraint=f"{table.removeprefix('obligations_')}_client_pair_fk",
                on_delete="RESTRICT",
            )
            for table in (CASE_TABLE, MEMBER_TABLE)
        ],
        *[
            add_client_composite_fk(
                table=table,
                column=column,
                parent_table=parent,
                constraint=f"{table.removeprefix('obligations_')}_{column}_scope_fk",
                on_delete="RESTRICT",
            )
            for table, column, parent in (
                (CASE_TABLE, "revision_id", "obligations_fiscalrevision"),
                (MEMBER_TABLE, "hold_id", CASE_TABLE),
                (MEMBER_TABLE, "document_id", "obligations_document"),
            )
        ],
        migrations.RunSQL(GRANTS_SQL, REVOKE_SQL),
        migrations.RunSQL(FENCE_SQL, FENCE_REVERSE_SQL),
        # Last forward, so it is the first backward operation.
        migrations.RunPython(migrations.RunPython.noop, refuse_reverse_while_held),
    ]
