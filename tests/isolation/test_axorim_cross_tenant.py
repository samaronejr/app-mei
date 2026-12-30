"""The Axorim model sweep: every new table, denied on every axis that matters.

T9-T24 added forty-plus models. `test_rls_coverage.py` proves each carries a policy
of the right SHAPE; this module proves the policy BEHAVES, at the row level, per
model: tenant B's seeded row is invisible under tenant A's context, the portal role
reaches exactly the declared tables, a composite foreign key refuses a cross-client
reference, and each table is verified non-empty under `app_test` so no denial above
passed on an empty table.

`transaction=True` throughout, for the same reason as `test_cross_tenant.py`: under a
plain `TestCase` the test already runs inside a transaction, so `SET LOCAL` values
would persist to the enclosing transaction on savepoint RELEASE. It also means
seeding happens per test — the uncommitted graphs a fixture would share are
truncated between tests — which is fine because `seed_model` only materialises the
dependency chain each case actually needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable

import pytest
from django.apps import apps as django_apps
from django.core.exceptions import FieldDoesNotExist
from django.db import (
    IntegrityError,
    ProgrammingError,
    connection,
    models,
    transaction,
)

from apps.clients.models import ClientCompany
from apps.core.models import TenantScopedModel
from apps.core.tenancy import client_context, tenant_context
from tests.conftest import PORTAL_COLUMN_SELECT, PORTAL_TABLES
from tests.isolation.axorim_seed import (
    CLIENT_PAIR_ONLY_MODELS,
    REQUIRED_TENANT_PAIRED_PARENTS,
    SeedContext,
    axorim_models,
    client_paired_fk_defs,
    client_paired_tables,
    make_seed_context,
    paired_parent_constraints,
    paired_parent_fks,
    paired_parent_targets,
    runtime_update_denied_tables,
    seed_model,
)
from tests.isolation.rolecheck import assert_isolated_role

pytestmark = pytest.mark.django_db(transaction=True)

PORTAL_ROLE = "app_portal"
FK_VIOLATION = "23503"
PRIVILEGE_DENIED = "42501"

MODELS: list[type[models.Model]] = axorim_models()
SCOPED_MODELS: list[type[models.Model]] = [
    model for model in MODELS if issubclass(model, TenantScopedModel)
]
# Client-scoped models: rows carrying a client foreign key (field `client`,
# column `client_id`). The swap probe applies to the subset whose table owns a
# (tenant, client, parent) composite — named per-row from the live catalog by
# client_paired_tables(), since parametrize lists cannot see the database.
CLIENT_SCOPED_MODELS: list[type[models.Model]] = [
    model
    for model in SCOPED_MODELS
    if any(field.attname == "client_id" for field in model._meta.fields)
]

# These tables grant UPDATE for state or retention changes, but their identity
# triggers forbid repointing a parent. The composite must be exercised by INSERT.
_INSERT_ONLY_IDENTITY_TABLES = frozenset(
    {
        "cycles_cycleamendment",
        "cycles_completionjustification",
        "cycles_actionproposal",
        "cycles_clientpublication",
        "delivery_outboundmessage",
    }
)


def _unscoped(model: type[models.Model]) -> models.Manager[models.Model]:
    """The manager that bypasses the ContextVar filter, so RLS carries it."""
    manager = model._base_manager
    return cast("models.Manager[models.Model]", cast("object", manager))


@pytest.fixture
def tenants() -> dict[str, SeedContext]:
    """Two firms with flags on; per-test seeding materialises rows on demand."""
    return {
        "alpha": make_seed_context("axr-alpha", "a"),
        "beta": make_seed_context("axr-beta", "b"),
    }


@pytest.fixture
def paired_fks() -> dict[tuple[str, str], str]:
    """The catalog's tenant-composites, read inside a test where DB is allowed."""
    return paired_parent_fks()


def _sibling_client(ctx: SeedContext) -> ClientCompany:
    """A second client in the same firm — what a smuggled reference would name."""
    key = "clients.clientcompany.sibling"
    if key not in ctx.rows:
        with tenant_context(ctx.tenant.id):
            # ALL_OBJECTS_OK: sibling fixture row under the seed tenant context
            ctx.rows[key] = ClientCompany.all_objects.create(
                tenant=ctx.tenant,
                legal_name=f"SIBLING {ctx.tag.upper()}",
                cnpj="55555555000155" if ctx.tag.endswith("a") else "66666666000166",
                is_mei=True,
            )
    row = ctx.rows[key]
    assert isinstance(row, ClientCompany)
    return row


def test_every_swept_model_is_tenant_scoped_or_named_platform() -> None:
    # Given the sweep set
    assert_isolated_role()

    # When the non-scoped members are listed
    unscoped = [m._meta.label for m in MODELS if not issubclass(m, TenantScopedModel)]

    # Then the only one is the platform metrics table (NON_TENANT_TABLES, portal
    # NONE) — anything else is a business table that forgot its tenant boundary.
    assert unscoped == ["automation.EvalRun"], unscoped


def test_rls_hides_tenant_b_rows_under_tenant_a() -> None:
    assert_isolated_role()
    failures: list[str] = []
    for model in SCOPED_MODELS:
        with transaction.atomic():
            tenants = _fresh_tenants()
            beta_row = seed_model(model, tenants["beta"])
            scoped = cast("type[TenantScopedModel]", model)
            with tenant_context(tenants["beta"].tenant.id):
                # ALL_OBJECTS_OK: owning-positive control as app_runtime, not BYPASSRLS.
                assert scoped.all_objects.filter(pk=beta_row.pk).count() == 1
            with tenant_context(tenants["alpha"].tenant.id):
                # ALL_OBJECTS_OK: RLS assertion must bypass the ContextVar filter.
                visible = scoped.all_objects.filter(pk=beta_row.pk).count()
            if visible != 0:
                failures.append(f"{model._meta.db_table} leaked a row across tenants")
            transaction.set_rollback(True)
    assert not failures, "\n".join(failures)


def _assert_column_scoped_portal_reads(
    model: type[models.Model],
    tenants: dict[str, SeedContext],
) -> None:
    """Read only declared columns, confined independently by tenant and client."""
    table = model._meta.db_table
    columns = PORTAL_COLUMN_SELECT[table]
    alpha, beta = tenants["alpha"], tenants["beta"]
    sibling = SeedContext(
        tenant=beta.tenant,
        client=_sibling_client(beta),
        user=beta.user,
        tag="portal-sibling-b",
    )
    expected = {
        ctx.tag: tuple(getattr(seed_model(model, ctx), column) for column in columns)
        for ctx in (alpha, beta, sibling)
    }

    # Each owning-positive control sees exactly its own row, not the two other
    # seeded rows. Mismatched tenant/client pairs isolate each RLS predicate.
    for ctx, client_id, rows in (
        (alpha, alpha.client.id, [expected[alpha.tag]]),
        (beta, beta.client.id, [expected[beta.tag]]),
        (sibling, sibling.client.id, [expected[sibling.tag]]),
        (alpha, beta.client.id, []),
        (beta, alpha.client.id, []),
    ):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(f"SET LOCAL ROLE {PORTAL_ROLE}")
            cursor.execute(
                "SELECT set_config('app.tenant_id', %s, true)", [str(ctx.tenant.id)]
            )
            cursor.execute(
                "SELECT set_config('app.client_id', %s, true)", [str(client_id)]
            )
            cursor.execute(f"SELECT {', '.join(columns)} FROM {table}")  # noqa: S608
            assert cursor.fetchall() == rows, f"{table} leaked or hid a receipt"

    # A readable projection must not become a readable receipt row. Check every
    # undeclared column, not only a timestamp or a table-level privilege probe.
    forbidden = ["*"] + [
        field.column
        for field in model._meta.concrete_fields
        if field.column not in columns
    ]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL ROLE {PORTAL_ROLE}")
        cursor.execute(
            "SELECT set_config('app.tenant_id', %s, true)", [str(beta.tenant.id)]
        )
        cursor.execute(
            "SELECT set_config('app.client_id', %s, true)", [str(beta.client.id)]
        )
        for projection in forbidden:
            with pytest.raises(ProgrammingError) as refusal, transaction.atomic():
                cursor.execute(f"SELECT {projection} FROM {table}")  # noqa: S608
            assert (
                getattr(refusal.value.__cause__, "sqlstate", None) == PRIVILEGE_DENIED
            )


def _fresh_tenants() -> dict[str, SeedContext]:
    return {
        "alpha": make_seed_context("axr-alpha", "a"),
        "beta": make_seed_context("axr-beta", "b"),
    }


def test_portal_role_access_matches_the_declared_decision() -> None:
    assert_isolated_role()
    failures: list[str] = []
    for model in SCOPED_MODELS:
        with transaction.atomic():
            tenants = _fresh_tenants()
            beta = tenants["beta"]
            seed_model(model, beta)
            table = model._meta.db_table
            if table in PORTAL_COLUMN_SELECT:
                _assert_column_scoped_portal_reads(model, tenants)
            else:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL ROLE {PORTAL_ROLE}")
                    cursor.execute(
                        "SELECT set_config('app.tenant_id', %s, true)",
                        [str(beta.tenant.id)],
                    )
                    cursor.execute(
                        "SELECT set_config('app.client_id', %s, true)",
                        [str(beta.client.id)],
                    )
                    try:
                        cursor.execute(f"SELECT count(*) FROM {table}")  # noqa: S608
                        row = cursor.fetchone()
                        count = int(row[0]) if row else -1
                        refused = None
                    except ProgrammingError as error:
                        refused = getattr(error.__cause__, "sqlstate", None)
                        count = -1
                    transaction.set_rollback(True)
                if table in PORTAL_TABLES:
                    if refused is not None:
                        failures.append(
                            f"{table} is portal-readable but refused "
                            f"(sqlstate={refused})"
                        )
                    elif count < 1:
                        failures.append(
                            f"{table} is portal-readable but saw {count} rows"
                        )
                elif refused != PRIVILEGE_DENIED:
                    failures.append(
                        f"{table} is not portal-declared yet read {count} rows "
                        f"(sqlstate={refused})"
                    )
            transaction.set_rollback(True)
    assert not failures, "\n".join(failures)


@pytest.fixture
def client_paired() -> set[str]:
    """Tables owning a (tenant, client, parent) composite, from the catalog."""
    return client_paired_tables()


@pytest.fixture
def client_paired_defs() -> dict[str, list[tuple[str, list[tuple[str, str, str]]]]]:
    """{table: [(name, extras)]} — the client-bearing composites, with bindings."""
    return client_paired_fk_defs()


@pytest.fixture
def append_only() -> set[str]:
    """Tables the runtime role cannot UPDATE — their probes must INSERT."""
    return runtime_update_denied_tables()


def _constraint_name(exc: object) -> str | None:
    """The refusing constraint's name, when Postgres diagnosed one."""
    cause = getattr(exc, "__cause__", exc)
    return getattr(getattr(cause, "diag", None), "constraint_name", None)


def _assert_specific_refusal(
    exc: BaseException,
    *,
    table: str,
    column: str,
    expected_constraint: str | set[str],
) -> None:
    """The refusal must be the named composite firing, not any earlier error.

    SQLSTATE 23503 must name the expected composite. A privilege refusal
    (42501) proves the composite never ran and must fail this assertion.
    """
    sqlstate = getattr(exc.__cause__, "sqlstate", None)
    assert sqlstate == FK_VIOLATION, (
        f"{table}.{column}: refusal came from sqlstate={sqlstate}, expected "
        f"the composite foreign key to fire (23503)"
    )
    expected = (
        expected_constraint
        if isinstance(expected_constraint, set)
        else {expected_constraint}
    )
    assert _constraint_name(exc) in expected, (
        f"{table}.{column} refused with constraint "
        f"{_constraint_name(exc)!r}, expected {sorted(expected)!r}"
    )


def test_a_paired_fk_rejects_the_cross_client_reference(
    client_paired: set[str],
    client_paired_defs: dict[str, list[tuple[str, list[tuple[str, str, str]]]]],
    append_only: set[str],
) -> None:
    assert_isolated_role()
    probed = 0
    for model in SCOPED_MODELS:
        table = model._meta.db_table
        if table not in client_paired:
            continue
        probed += 1
        if table in _TRIGGER_ALTER_TABLES:
            alpha = _fresh_tenants()["alpha"]
            row = seed_model(model, alpha)
            sibling = _sibling_client(alpha)
            overrides: dict[str, object] = {"client": sibling}
            if table in _SWAP_INSERT_PROBES:
                overrides.update(_SWAP_INSERT_PROBES[table](model, alpha, row))
            with (
                tenant_context(alpha.tenant.id),
                client_context(sibling.id),
                pytest.raises((IntegrityError, ProgrammingError)) as exc,
                transaction.atomic(),
            ):
                _clone_insert(model, row, alpha, overrides)
            _assert_specific_refusal(
                exc.value,
                table=table,
                column="client_id",
                expected_constraint={
                    name for name, _extras in client_paired_defs[table]
                },
            )
            _clear_tenants_if_trigger_table(table)
            continue
        with transaction.atomic():
            alpha = _fresh_tenants()["alpha"]
            row = seed_model(model, alpha)
            sibling = _sibling_client(alpha)
            if (
                table in append_only
                or table in _SWAP_INSERT_PROBES
                or table in _INSERT_ONLY_IDENTITY_TABLES
            ):
                overrides = {"client": sibling}
                if table in _SWAP_INSERT_PROBES:
                    overrides.update(_SWAP_INSERT_PROBES[table](model, alpha, row))
                with (
                    tenant_context(alpha.tenant.id),
                    client_context(sibling.id),
                    pytest.raises((IntegrityError, ProgrammingError)) as exc,
                    transaction.atomic(),
                ):
                    _clone_insert(model, row, alpha, overrides)
                _assert_specific_refusal(
                    exc.value,
                    table=table,
                    column="client_id",
                    expected_constraint={
                        name for name, _extras in client_paired_defs[table]
                    },
                )
            else:
                with (
                    tenant_context(alpha.tenant.id),
                    pytest.raises((IntegrityError, ProgrammingError)) as exc,
                    transaction.atomic(),
                ):
                    _unscoped(model).filter(pk=row.pk).update(client_id=sibling.pk)
                names = [n for n, _e in client_paired_defs[table]]
                sqlstate = getattr(exc.value.__cause__, "sqlstate", None)
                assert sqlstate == FK_VIOLATION, (
                    f"{table}: expected the composite FK to fire (23503), "
                    f"got sqlstate={sqlstate}"
                )
                assert _constraint_name(exc.value) in names, (
                    f"{table} refused with {_constraint_name(exc.value)!r}, "
                    f"expected one of {names}"
                )
            transaction.set_rollback(True)
    assert probed > 0


# Tables where the swap must arrive as an INSERT, each with the extra columns a
# usable clone needs: their seeded rows hold all-NULL client-paired columns, so
# only a row born mismatched exercises the composite.
def _agentrun_swap_parent(
    model: type[models.Model], ctx: SeedContext, row: models.Model
) -> dict[str, object]:
    document = seed_model(django_apps.get_model("obligations", "Document"), ctx)
    return {"document": document}


def _taxprofile_swap_parent(
    model: type[models.Model], ctx: SeedContext, row: models.Model
) -> dict[str, object]:
    return {"correction_of": row}


def _deliveryeffect_swap_parent(
    model: type[models.Model], ctx: SeedContext, row: models.Model
) -> dict[str, object]:
    message = seed_model(django_apps.get_model("delivery", "OutboundMessage"), ctx)
    return {"message": message}


def _authority_swap_parent(
    model: type[models.Model], ctx: SeedContext, row: models.Model
) -> dict[str, object]:
    document = seed_model(django_apps.get_model("obligations", "Document"), ctx)
    return {"evidence_document": document}


def _issue_swap_parent(
    model: type[models.Model], ctx: SeedContext, row: models.Model
) -> dict[str, object]:
    link = seed_model(django_apps.get_model("integrations", "ClientProviderLink"), ctx)
    return {"link": link}


def _providereffectbarrier_swap_parent(
    model: type[models.Model], ctx: SeedContext, row: models.Model
) -> dict[str, object]:
    call = seed_model(django_apps.get_model("integrations", "ProviderCall"), ctx)
    return {"call": call}


_SWAP_INSERT_PROBES: dict[
    str,
    Callable[
        [type[models.Model], SeedContext, models.Model],
        dict[str, object],
    ],
] = {
    "automation_agentrun": _agentrun_swap_parent,
    "clients_taxprofile": _taxprofile_swap_parent,
    "delivery_deliveryeffect": _deliveryeffect_swap_parent,
    # AXRM-008: both client-paired parents are nullable, so the seeded row holds
    # NULLs and only a clone born with alpha's parent on the sibling client probes.
    "integrations_authorityrecord": _authority_swap_parent,
    "integrations_integrationissue": _issue_swap_parent,
    "integrations_providereffectbarrier": _providereffectbarrier_swap_parent,
}


def _model_for_table(table: str) -> type[models.Model] | None:
    """The swept model whose db_table is `table`, or None."""
    for candidate in SCOPED_MODELS:
        if candidate._meta.db_table == table:
            return candidate
    return None


def _paired_targets(
    paired: dict[tuple[str, str], str],
) -> dict[str, list[str]]:
    """{table: [parent column]} — composites carrying tenant_id plus a parent."""
    swept = {m._meta.db_table for m in SCOPED_MODELS}
    targets: dict[str, list[str]] = {}
    for table, column in paired:
        if table in swept:
            targets.setdefault(table, []).append(column)
    return targets


def test_the_tenant_composites_match_the_declared_manifest() -> None:
    assert paired_parent_constraints() == REQUIRED_TENANT_PAIRED_PARENTS


# Tables that ALTER TABLE ... DISABLE TRIGGER during clone-insert probes;
# PostgreSQL forbids that DDL inside the same transaction as uncommitted inserts.
_TRIGGER_ALTER_TABLES = frozenset(
    {
        "cycles_actionproposal",
        "cycles_clientpublication",
        "delivery_outboundmessage",
    }
)


def _clear_tenants_if_trigger_table(table: str) -> None:
    if table in _TRIGGER_ALTER_TABLES:
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            cursor.execute("TRUNCATE tenants_tenant, accounts_user CASCADE")
            cursor.execute("SET ROLE app_runtime")


def test_paired_fks_reject_cross_tenant_parents(
    paired_fks: dict[tuple[str, str], str],
    client_paired_defs: dict[str, list[tuple[str, list[tuple[str, str, str]]]]],
    append_only: set[str],
) -> None:
    assert_isolated_role()
    targets = paired_parent_targets()
    probed = 0
    for model in SCOPED_MODELS:
        table = model._meta.db_table
        parent_columns = sorted(
            {
                column
                for name, column, _ in REQUIRED_TENANT_PAIRED_PARENTS
                if name == table
            }
        )
        if not parent_columns:
            continue
        missing = [
            column for column in parent_columns if (table, column) not in paired_fks
        ]
        assert not missing, (
            f"{table} lost a declared tenant-composite parent: {missing}"
        )
        if table in _TRIGGER_ALTER_TABLES:
            tenants = _fresh_tenants()
            probe = _ParentProbe(
                alpha=tenants["alpha"],
                beta=tenants["beta"],
                paired_fks=paired_fks,
                client_paired_defs=client_paired_defs,
                append_only=append_only,
                targets=targets,
            )
            child = seed_model(model, tenants["alpha"])
            for column in parent_columns:
                probe.run(model, child, column)
                probed += 1
            _clear_tenants_if_trigger_table(table)
        else:
            with transaction.atomic():
                tenants = _fresh_tenants()
                probe = _ParentProbe(
                    alpha=tenants["alpha"],
                    beta=tenants["beta"],
                    paired_fks=paired_fks,
                    client_paired_defs=client_paired_defs,
                    append_only=append_only,
                    targets=targets,
                )
                child = seed_model(model, tenants["alpha"])
                for column in parent_columns:
                    probe.run(model, child, column)
                    probed += 1
                transaction.set_rollback(True)
    assert probed > 0


@dataclass
class _ParentProbe:
    """Per-run catalogs for the cross-tenant parent probe."""

    alpha: SeedContext
    beta: SeedContext
    paired_fks: dict[tuple[str, str], str]
    client_paired_defs: dict[str, list[tuple[str, list[tuple[str, str, str]]]]]
    append_only: set[str]
    targets: dict[tuple[str, str], tuple[str, str]]

    def run(self, model: type[models.Model], child: models.Model, column: str) -> None:
        """Probe one composite parent column: repoint or insert at B's parent."""
        table = model._meta.db_table
        parent_model = _parent_model_for(model, column, self.targets)
        if parent_model is None or parent_model is model:
            return
        beta_parent = seed_model(parent_model, self.beta)

        # A beta-side value for the probed column violates every composite that
        # binds (tenant_id, <column>) — the paired constraint plus any
        # client-bearing composite sharing the column. Assert the refusal names
        # one of them, never a bare privilege denial.
        expected = {n for n in [self.paired_fks.get((table, column))] if n}
        expected |= {
            cname
            for cname, extras in self.client_paired_defs.get(table, [])
            if column in {lcol for lcol, _rt, _rc in extras}
        }

        if (
            (table, column) in _INSERT_PROBE_COLUMNS
            or table in self.append_only
            or table in _INSERT_ONLY_IDENTITY_TABLES
        ):
            exc = self._insert_probe(model, child, column, beta_parent)
        else:
            exc = self._update_probe(model, child, column, beta_parent)
        _assert_specific_refusal(
            exc, table=table, column=column, expected_constraint=expected
        )

    def _insert_probe(
        self,
        model: type[models.Model],
        child: models.Model,
        column: str,
        beta_parent: models.Model,
    ) -> BaseException:
        """The INSERT-side probe for columns the update path cannot reach.

        Guarded columns (bulkitem's immutability trigger, evidencerequest's
        CHECK) and every append-only table (the runtime role lacks UPDATE, so
        an update probe dies as 42501 before any FK runs) need a fresh row
        born with the cross-tenant parent.
        """
        overrides: dict[str, object] = {column: beta_parent.pk}
        if model._meta.db_table == "cycles_evidencerequest":
            overrides["kind"] = "comprovante"
        if model._meta.db_table == "integrations_authorityrecord":
            # AXRM-008: a clone of the seeded root would hit the one-root unique
            # (23505) first; another catalog service is a fresh root.
            overrides.update(service="pagtoweb", code="00004")
        if model._meta.db_table == "obligations_federalpayment":
            # AXRM-014: an unchanged clone would hit the per-client document-number
            # unique (23505) before the composite could fire.
            overrides["numero_documento"] = "clone-numero"
        with (
            tenant_context(self.alpha.tenant.id),
            client_context(self.alpha.client.id),
            pytest.raises((IntegrityError, ProgrammingError)) as exc,
            transaction.atomic(),
        ):
            _clone_insert(model, child, self.alpha, overrides)
        return exc.value

    def _update_probe(
        self,
        model: type[models.Model],
        child: models.Model,
        column: str,
        beta_parent: models.Model,
    ) -> BaseException:
        """Repoint alpha's row at beta's parent; the composite must refuse."""
        with (
            tenant_context(self.alpha.tenant.id),
            pytest.raises((IntegrityError, ProgrammingError)) as exc,
            transaction.atomic(),
        ):
            _unscoped(model).filter(pk=child.pk).update(**{column: beta_parent.pk})
        return exc.value


def _parent_model_for(
    model: type[models.Model],
    column: str,
    targets: dict[tuple[str, str], tuple[str, str]],
) -> type[models.Model] | None:
    """The model a composite parent column points at, or None when unprobable.

    The Django FK when the column is a real ORM field; otherwise the
    constraint's referenced table is the parent (a plain UUID column). Only
    columns binding the remote 'id' count as parents: exact-FK twins bind
    remote 'revision'/'digest' and are skipped.
    """
    table = model._meta.db_table
    remote_table, remote_col = targets.get((table, column), ("", ""))
    if remote_col != "id":
        return None
    try:
        field = model._meta.get_field(column.removesuffix("_id"))
    except FieldDoesNotExist:
        field = None
    parent_model = getattr(getattr(field, "remote_field", None), "model", None)
    if parent_model is None or isinstance(parent_model, str):
        if not remote_table or remote_table == table:
            return None
        return _model_for_table(remote_table)
    return cast("type[models.Model]", parent_model)


# (table, column) pairs whose UPDATE path is guarded before the composite
# fires, so the cross-tenant probe must run as an INSERT instead.
_INSERT_PROBE_COLUMNS = frozenset(
    {
        ("cycles_bulkitem", "operation_id"),
        ("cycles_evidencerequest", "obligation_id"),
    }
)


def _clone_insert(
    model: type[models.Model],
    child: models.Model,
    ctx: SeedContext,
    overrides: dict[str, object],
) -> models.Model:
    """INSERT a copy of `child` with `overrides` — the guarded-table probe."""
    kwargs: dict[str, object] = {
        field.attname: getattr(child, field.attname)
        for field in model._meta.fields
        if not field.auto_created and field.name != "id"
    }
    attnames = {field.name: field.attname for field in model._meta.fields}
    kwargs.update(
        {
            attnames.get(name, name): (
                value.pk if isinstance(value, models.Model) else value
            )
            for name, value in overrides.items()
        }
    )
    kwargs.pop("id", None)
    # A row-clone must differ from `child` on whatever makes it unique; the
    # effect_key/position pair is the bulkitem uniqueness an unchanged clone
    # would collide with before the composite fires.
    if "effect_key" in kwargs:
        kwargs["effect_key"] = f"clone-{kwargs['effect_key']}"
    for column in ("position", "amendment", "number"):
        if column in kwargs:
            kwargs[column] = cast("int", kwargs[column]) + 1
    for column in ("business_intent_key", "idempotency_key", "business_effect_key"):
        if column in kwargs:
            kwargs[column] = f"clone-{kwargs[column]}"[:64]

    # Frozen manifests/publications reject mismatched identities BEFORE any FK
    # can run. Isolate that separate layer for this synthetic composite probe:
    # disable only its named user trigger, retain RLS and every FK, then INSERT
    # as app_runtime. The savepoint is always rolled back, including when a
    # broken composite unexpectedly accepts the row, restoring the trigger.
    identity_trigger = {
        "cycles_actionproposal": "cycles_frozen_proposal",
        "cycles_clientpublication": "cycles_frozen_publication",
        "delivery_outboundmessage": "delivery_notice_binding_guard",
    }.get(model._meta.db_table)
    with transaction.atomic():
        if identity_trigger is not None:
            with connection.cursor() as cursor:
                cursor.execute("RESET ROLE")
                table = connection.ops.quote_name(model._meta.db_table)
                trigger = connection.ops.quote_name(identity_trigger)
                cursor.execute(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}")
                cursor.execute("SET ROLE app_runtime")
        assert_isolated_role()
        try:
            return _unscoped(model).create(**kwargs)
        finally:
            transaction.set_rollback(True)


def test_every_client_scoped_table_is_probed_or_decided(
    paired_fks: dict[tuple[str, str], str],
    client_paired: set[str],
) -> None:
    # Given the catalog's composites over swept tables
    assert_isolated_role()
    probed = set(_paired_targets(paired_fks)) | client_paired

    # Then every client-scoped swept table is reached by at least one probe, or is
    # a declared pair-only table. A new table that composites on neither axis
    # fails here named rather than passing unprobed.
    unprobed = [
        m._meta.db_table
        for m in CLIENT_SCOPED_MODELS
        if m._meta.db_table not in probed
        and m._meta.db_table not in CLIENT_PAIR_ONLY_MODELS
    ]
    assert not unprobed, f"client-scoped tables no probe reaches: {unprobed}"
