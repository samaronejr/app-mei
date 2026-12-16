"""Test-suite wiring for the database role split.

Two things happen here, and both are load-bearing for every isolation assertion in
this project:

1. After migrations, `app_runtime` is granted DML on the freshly created test tables.
   Neither `ALTER DEFAULT PRIVILEGES` nor the main database's ACLs reach them — test
   databases are built from `template1` and their tables are owned by `app_test` — so
   without this the suite dies with `permission denied` before reaching a policy.
2. Every database test runs its assertions under `SET ROLE app_runtime`. The login
   role is `app_test`, which owns the tables and holds `BYPASSRLS`; leaving it in place
   would let every cross-tenant test pass while reading every tenant's rows.
"""

import importlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from django.apps import apps as django_apps
from django.core.cache import cache
from django.db import connection
from pytest_django import DjangoDbBlocker

RUNTIME_ROLE = "app_runtime"
PORTAL_ROLE = "app_portal"

# Explicit NONE decisions, mirroring the PORTAL_NONE declarations in roles.sql.
# No grant is issued. Tenant-scoped tables also carry a restrictive portal policy.
# EvalRun is platform-only synthetic metrics, with no tenant content or portal grant.
PORTAL_DENIED_TABLES = (
    "automation_agentrun",
    "automation_evalrun",
    "authz_usercapabilitygrant",
    "clients_clientcontact",
    "clients_importbatch",
    "clients_importrow",
    # Playbook definitions are firm-internal editor content (todo 8): no portal
    # grant, and each table carries a DenyPortalAccess policy from its migration.
    "cycles_playbook",
    "cycles_playbookversion",
    "cycles_playbookstep",
    "cycles_cycletask",
    "cycles_cycleamendment",
    "cycles_internalnote",
    "cycles_exceptioninternal",
    # T11: firm-only request instructions and waiver reasons.
    "cycles_requestinternal",
    # T13: extracted/reviewed field values and review decisions are firm-only.
    "cycles_extractedfield",
    "cycles_review",
    "cycles_actionproposal",
    "cycles_approval",
    "cycles_actionexecution",
    "cycles_evidenceindex",
    "cycles_evidenceexport",
    "cycles_exportattempt",
    "cycles_completiongeneration",
    "cycles_completionjustification",
    "cycles_legalhold",
    "cycles_contentpurgeclaim",
    "cycles_savedview",
    "cycles_briefingfeedback",
    "cycles_bulkoperation",
    "cycles_bulkitem",
    "delivery_outboundmessage",
    "delivery_deliveryattempt",
    "delivery_deliveryeffect",
    "delivery_automationpause",
    "delivery_tenantnoticepolicy",
    # AXRM-006: the registry seed ledger is platform migration bookkeeping with no
    # tenant content. Mirrors `-- PORTAL_NONE: fiscal_municipalityseedrow`.
    "fiscal_municipalityseedrow",
    # AXRM-007: the regional capability seed's ledger, platform bookkeeping.
    # Mirrors `-- PORTAL_NONE: authz_capabilityseedrow`.
    "authz_capabilityseedrow",
    # AXRM-007: provider connections and client provider links are firm-side
    # configuration (ADR-0008, INV-R10); each table also carries DenyPortalAccess
    # from integrations.0001. Mirrors the `-- PORTAL_NONE: integrations_*` lines.
    "integrations_providerconnection",
    "integrations_providerbudget",
    "integrations_providerreservation",
    "integrations_clientproviderlink",
    # AXRM-008: client authority, the firm termo record and owned provider problems
    # are firm-side (INV-R10); DenyPortalAccess from integrations.0002. Mirrors the
    # `-- PORTAL_NONE: integrations_*` lines added with them.
    "integrations_authorityrecord",
    "integrations_firmauthorization",
    "integrations_integrationissue",
    "integrations_providercall",
    "integrations_providercallattempt",
    "integrations_providereffectbarrier",
    "integrations_cienciarecord",
    "integrations_providerexecutionepoch",
    # AXRM-009: the client-less SP-TERMO submission and its attempt receipts.
    "integrations_firmprovidercall",
    "integrations_firmprovidercallattempt",
    # AXRM-014: federal consultation receipts, payment documents and SITFIS reports
    # are firm-side (INV-R10); DenyPortalAccess from obligations.0024. Mirrors the
    # `-- PORTAL_NONE: obligations_federal*` / `_fiscalsituationreport` lines.
    "obligations_federalconsultation",
    "obligations_federalpayment",
    "obligations_fiscalsituationreport",
    "obligations_fiscaldocument",
    "obligations_fiscalrevision",
    "obligations_revisionartifact",
    "obligations_fiscalauthorizationhold",
    "obligations_fiscalholdmember",
    "obligations_fiscaleffectivechange",
    "integrations_firmintegrationissue",
    "integrations_firmproviderreservation",
    # AXRM-015: PAGTOWEB consultations are firm-side (INV-R10); DenyPortalAccess from
    # integrations.0007. Mirrors `-- PORTAL_NONE: integrations_paymentquery`.
    "integrations_paymentquery",
    # AXRM-015: a kept paid page awaiting settlement, firm-side like its consultation;
    # DenyPortalAccess from integrations.0010. Mirrors its `-- PORTAL_NONE:` line.
    "integrations_paymentpage",
    # AXRM-016: the SITFIS review is firm-side; DenyPortalAccess from cycles.0022.
    # Mirrors `-- PORTAL_NONE: cycles_federalreportreview` in ops/sql/roles.sql.
    "cycles_federalreportreview",
    "cycles_fiscaldocumentreview",
    "integrations_syncstream",
    "integrations_syncrun",
    "integrations_captureacquisition",
    "tenants_billingaccount",
    "tenants_usagerecord",
    "tenants_notificationpreference",
    "tenants_firmoutboundmessage",
    "tenants_accountexport",
    "tenants_accountexportattempt",
    # T23: a support grant names the platform actor and the owner's decision —
    # firm-internal by definition, so the portal never sees the table at all.
    # Mirrors `-- PORTAL_NONE: tenants_supportgrant` in ops/sql/roles.sql and the
    # DenyPortalAccess policy in tenants.0012.
    "tenants_supportgrant",
)

# Tables whose migrations revoke write access. Listed here rather than discovered so
# that a new append-only table which forgets its revoke is a visible omission.
APPEND_ONLY_TABLES = (
    "audit_event",
    "audit_platformevent",
    "obligations_sourceobservation",
    "cycles_cycleevent",
    "cycles_approval",
    "cycles_actionexecution",
    "cycles_clientacknowledgement",
    "cycles_evidenceindex",
    "cycles_completiongeneration",
    "delivery_deliveryattempt",
    "delivery_deliveryeffect",
    "integrations_providercallattempt",
    "integrations_providereffectbarrier",
    "integrations_firmprovidercallattempt",
    "tenants_usagerecord",
    # AXRM-008: authority revisions and firm termo records are append-only.
    "integrations_authorityrecord",
    "integrations_firmauthorization",
    # AXRM-014: federal payment documents are append-only.
    "obligations_federalpayment",
    "obligations_fiscalrevision",
    "obligations_revisionartifact",
    "obligations_fiscalauthorizationhold",
    "obligations_fiscalholdmember",
    "obligations_fiscaleffectivechange",
    # AXRM-016: SITFIS reviews are append-only.
    "cycles_federalreportreview",
    "cycles_fiscaldocumentreview",
    "integrations_captureacquisition",
)

# AXRM-015: the one column UPDATE an append-only table admits. obligations.0026's
# trigger lets matched_obligation_id go from NULL to an obligation once; REVOKE ALL
# above also drops column grants, so this is re-applied after it, as in roles.sql.
APPEND_ONLY_COLUMN_UPDATE: dict[str, tuple[str, ...]] = {
    "obligations_federalpayment": ("matched_obligation_id",),
    # AXRM-022 22-05 i(b): a review case's resolution is set once staff resolve it.
    "obligations_fiscalauthorizationhold": ("resolution", "version"),
}

# AXR1-023: writable-but-undeletable tables — UPDATE stays (revocation sets
# revoked_at) while DELETE is refused, because the row is the audit trail. The
# same REVOKE+GRANT pair lives in ops/sql/roles.sql and tenants.0012.
NO_DELETE_TABLES = ("tenants_supportgrant", "integrations_cienciarecord")

# app_portal's allow-list, mirroring ops/sql/roles.sql. SELECT only, and enumerated
# rather than blanket so every other table — accounts_user, mfa_authenticator,
# django_session, and clients_clientcontact, which is portal-NONE in R1 — stays
# unreadable by the portal role (the import tables and the three cycles_* tables
# are in PORTAL_DENIED_TABLES).
PORTAL_TABLES = (
    "clients_clientcompany",
    "clients_clientassignment",
    "clients_clienttag",
    "clients_onboardingitem",
    "clients_engagement",
    "clients_taxprofile",
    "cycles_servicecycle",
    "cycles_clientpublication",
    # AXRM-012/049: SELECT excludes interno requests and hidden obligations; link
    # SELECT needs a visible document AND request, INSERT needs a visible request.
    # Real-role probes: test_portal_reference_visibility.py.
    "cycles_evidencerequest",
    "cycles_evidencelink",
    # AXRM-012: SELECT also requires a parent Document visible to app_portal; INSERT
    # keeps the client-only check. Real-role probes: test_portal_intake_visibility.py.
    "cycles_documentintake",
    # T14: client-visible exceptions only (the policy adds client_visible).
    "cycles_exception",
    # AXRM-012: all columns SELECT only for this client AND portal_visible.
    "obligations_obligation",
    "obligations_monthlyrevenue",
    # AXRM-012: visibility/provenance are readable only on visible rows. Provider
    # originals (and their receipt refs) are private; INSERT is pinned to a human
    # upload_portal with portal_visible=True and no receipt by the database trigger.
    # AXRM-012 review 2: SELECT also requires the bound obligation (if any) visible.
    "obligations_document",
    # AXRM-012: SELECT also requires every supersedes-chain member's subject and
    # evidence link visible (obligations_observation_chain, EXECUTE for app_portal).
    "obligations_sourceobservation",
)

# T60: exact receipt lookup only, not table-wide SELECT. Keep this decision separate
# from PORTAL_TABLES so SELECT * and every other receipt column remain refused.
PORTAL_COLUMN_SELECT: dict[str, tuple[str, ...]] = {
    "cycles_clientacknowledgement": (
        "tenant_id",
        "publication_id",
        "publication_digest",
        "user_id",
    ),
}

# app_portal's WRITE allow-list, mirroring the second DO block in ops/sql/roles.sql. A
# separate tuple from the read list because the two are different sets and always will
# be: the portal reads its client's obligations and revenue, and writes only the vault.
# INSERT only -- see the roles.sql comment for why UPDATE, DELETE, TRUNCATE, REFERENCES
# and every sequence privilege are each withheld deliberately rather than incidentally.
# T11 adds the upload-against-request rows; cycles_cycleevent is INSERT-only (no
# SELECT), the one write the portal cannot read back.
PORTAL_WRITE_TABLES = (
    "obligations_document",
    "cycles_evidencelink",
    "cycles_documentintake",
    "cycles_cycleevent",
    "cycles_clientacknowledgement",
)


@pytest.fixture(scope="session")
def django_db_setup(
    django_db_setup: None,
    django_db_blocker: DjangoDbBlocker,
) -> None:
    """Grant the runtime role access to the tables migrations just created.

    `ALTER DEFAULT PRIVILEGES` only affects objects created *afterwards*, so the
    statement in `ops/sql/roles.sql` is inert for tables that already exist. The
    explicit `ON ALL TABLES` grant below is what actually lands.
    """
    with django_db_blocker.unblock(), connection.cursor() as cursor:
        cursor.execute(f"GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE}")
        cursor.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE "
            f"ON ALL TABLES IN SCHEMA public TO {RUNTIME_ROLE}",
        )
        cursor.execute(
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {RUNTIME_ROLE}",
        )
        # The blanket grant above would silently restore UPDATE/DELETE on the
        # append-only audit tables, so the revoke is re-applied as the last statement.
        # Note the grant above enumerates privileges rather than using ALL: a blanket
        # GRANT ALL would also hand back TRUNCATE, which is a privilege of its own,
        # is documented as NOT subject to row-level security, and would empty an
        # append-only table without firing a single row trigger.
        for table in APPEND_ONLY_TABLES:
            cursor.execute(
                f"""
                DO $$
                BEGIN
                    IF to_regclass('public.{table}') IS NOT NULL THEN
                        REVOKE ALL ON {table} FROM {RUNTIME_ROLE};
                        GRANT SELECT, INSERT ON {table} TO {RUNTIME_ROLE};
                    END IF;
                END
                $$
                """,
            )
        for table, columns in APPEND_ONLY_COLUMN_UPDATE.items():
            cursor.execute(
                f"""
                DO $$
                BEGIN
                    IF to_regclass('public.{table}') IS NOT NULL THEN
                        GRANT UPDATE ({", ".join(columns)}) ON {table}
                            TO {RUNTIME_ROLE};
                    END IF;
                END
                $$
                """,
            )
        for table in NO_DELETE_TABLES:
            cursor.execute(
                f"""
                DO $$
                BEGIN
                    IF to_regclass('public.{table}') IS NOT NULL THEN
                        REVOKE ALL ON {table} FROM {RUNTIME_ROLE};
                        GRANT SELECT, INSERT, UPDATE ON {table} TO {RUNTIME_ROLE};
                    END IF;
                END
                $$
                """,
            )
        cursor.execute(
            "REVOKE ALL ON integrations_providerexecutionepoch FROM app_runtime"
        )
        cursor.execute(
            "GRANT SELECT ON integrations_providerexecutionepoch TO app_runtime"
        )
        # roles.sql runs from the init hook against an empty cluster, so its own guarded
        # grant reaches none of these tables. Without the grant below every portal
        # assertion dies with `permission denied` before it reaches a policy — and the
        # write-denial test would pass for entirely the wrong reason.
        cursor.execute(f"GRANT USAGE ON SCHEMA public TO {PORTAL_ROLE}")
        for table in PORTAL_TABLES:
            cursor.execute(
                f"""
                DO $$
                BEGIN
                    IF to_regclass('public.{table}') IS NOT NULL THEN
                        GRANT SELECT ON {table} TO {PORTAL_ROLE};
                    END IF;
                END
                $$
                """,
            )
        for table in PORTAL_WRITE_TABLES:
            cursor.execute(
                f"""
                DO $$
                BEGIN
                    IF to_regclass('public.{table}') IS NOT NULL THEN
                        GRANT INSERT ON {table} TO {PORTAL_ROLE};
                    END IF;
                END
                $$
                """,
            )
        # T60: mirror roles.sql's column-only lookup; SELECT * stays denied.
        cursor.execute(
            "GRANT SELECT (tenant_id, publication_id, publication_digest, user_id) "
            "ON cycles_clientacknowledgement TO app_portal"
        )


def _wants_database(request: pytest.FixtureRequest) -> bool:
    if request.node.get_closest_marker("django_db") is not None:
        return True
    return bool({"db", "transactional_db"} & set(request.fixturenames))


@pytest.fixture(autouse=True)
def _assume_runtime_role(request: pytest.FixtureRequest) -> Iterator[None]:
    """Run each database test's assertions as the unprivileged application role.

    Requesting `db` rather than declaring it as a parameter keeps non-database tests
    off the database entirely, while still ordering this fixture *after* pytest-django
    has flushed and *before* it flushes again on teardown. That ordering is required:
    `TransactionTestCase` truncates as the current role, and `app_runtime` cannot
    truncate tables owned by `app_test`.
    """
    if not _wants_database(request):
        yield
        return

    request.getfixturevalue("db")
    with connection.cursor() as cursor:
        cursor.execute(f"SET ROLE {RUNTIME_ROLE}")
    try:
        yield
    finally:
        if connection.connection is not None:
            with connection.cursor() as cursor:
                cursor.execute("RESET ROLE")


@pytest.fixture(autouse=True)
def _seeded_capability_matrix(request: pytest.FixtureRequest) -> None:
    """Restore the permission matrix that a transactional test truncates away.

    `authz_capability` and `authz_rolegrant` are reference data written by a data
    migration, so every real deployment has them. `TransactionTestCase` truncates every
    table and does not replay `RunPython`, which leaves `can()` resolving against an
    empty matrix — and an empty matrix denies everything, silently, in whatever test
    happens to run next. Restoring it here makes the test database represent production
    rather than an artifact of the test runner.

    The data migrations' own seed functions are reused rather than reimplemented, so the
    matrix can never be seeded one way by migrate and another way by the suite. They are
    idempotent, and the existence check keeps the common case to one query.

    EVERY authz migration exposing a `seed` is replayed, in order, rather than `0002`
    alone. Naming one migration meant a capability added by a later one was simply
    absent
    after a flush: `can()` answered NONE, the view 403'd, and the test passed in
    isolation
    and failed in the suite. Discovery keeps the next capability from repeating it.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    capability = django_apps.get_model("authz", "Capability")
    if capability.objects.exists():
        return
    directory = Path(__file__).resolve().parents[1] / "apps" / "authz" / "migrations"
    for path in sorted(directory.glob("0*.py")):
        migration = importlib.import_module(f"apps.authz.migrations.{path.stem}")
        seed = getattr(migration, "seed", None)
        if callable(seed):
            seed(django_apps, None)


@pytest.fixture(autouse=True)
def _seeded_municipalities(request: pytest.FixtureRequest) -> None:
    """Restore the municipality registry that a transactional test truncates away.

    Same reasoning as the capability matrix above: `fiscal_municipality` is platform
    reference data written by a data migration, so every real deployment has it, and
    `TransactionTestCase` truncates it without replaying `RunPython`. Left empty, every
    municipality lookup would answer `unknown` — which is a *valid* answer, so the
    resulting tests would pass while asserting nothing about the seeded path.

    The data migration's own seed function is reused rather than reimplemented.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    municipality = django_apps.get_model("fiscal", "Municipality")
    if municipality.objects.exists():
        return
    migration = importlib.import_module("apps.fiscal.migrations.0002_seed_capitals")
    migration.seed_from_global_registry()
    regional = importlib.import_module("apps.fiscal.migrations.0003_seed_rio_metro")
    regional.seed_from_global_registry()


@pytest.fixture(autouse=True)
def _seeded_fiscal_parameters(request: pytest.FixtureRequest) -> None:
    """Restore the fiscal parameters that a transactional test truncates away.

    Same reasoning as the two fixtures above, with a sharper edge. The obligation
    engine reads every limit and deadline from this table and `parameter_for` raises
    `NoEffectiveParameter` rather than defaulting, so an empty table turns every
    threshold and due-date test into an error about missing seed data — and a test
    written to assert that raise would pass while exercising nothing.

    The data migration's own seed function is reused rather than reimplemented, so
    the table can never be filled one way by migrate and another way by the suite.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    parameter = django_apps.get_model("obligations", "FiscalParameter")
    if parameter.objects.exists():
        return
    migration = importlib.import_module(
        "apps.obligations.migrations.0002_seed_2026_parameters",
    )
    migration.seed_from_global_registry()


@pytest.fixture(autouse=True)
def _seeded_obligation_types(request: pytest.FixtureRequest) -> None:
    """Restore the obligation types that a transactional test truncates away.

    Without them every due-date test raises `ObligationType.DoesNotExist`, and the
    generator has nothing to generate — which reads as "no obligations are due",
    the one answer this product must never produce by accident.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    obligation_type = django_apps.get_model("obligations", "ObligationType")
    if obligation_type.objects.exists():
        return
    migration = importlib.import_module(
        "apps.obligations.migrations.0003_seed_obligation_types",
    )
    migration.seed_from_global_registry()


@pytest.fixture(autouse=True)
def _seeded_due_rule_eras(request: pytest.FixtureRequest) -> None:
    """Restore the due-rule eras that a transactional test truncates away.

    An empty era table does not read as "no deadline": `due_rule_for` raises, so
    every calendar test would fail with a missing-seed error instead of the
    assertion it was written to make.

    The obligation types are pulled explicitly rather than trusted to run first.
    Each era carries a PROTECTed foreign key to one, so a truncation that emptied
    both tables would leave this insert failing on a missing parent — and autouse
    fixtures at the same scope are ordered by declaration only until one of them
    grows a dependency, which is not a property worth betting a red suite on.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    request.getfixturevalue("_seeded_obligation_types")
    due_rule = django_apps.get_model("obligations", "ObligationDueRule")
    if due_rule.objects.exists():
        return
    migration = importlib.import_module(
        "apps.obligations.migrations.0015_seed_due_rule_eras",
    )
    migration.seed_due_rule_eras_from_global_registry()


@pytest.fixture(autouse=True)
def _seeded_national_holidays(request: pytest.FixtureRequest) -> None:
    """Restore the holiday calendar that a transactional test truncates away.

    An empty holiday table does not raise: it answers "every weekday is a business
    day". That is a valid-looking answer and a wrong one, so a due-date test would
    pass while asserting nothing about the calendar it exists to exercise.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    holiday = django_apps.get_model("obligations", "Holiday")
    if holiday.objects.exists():
        return
    migration = importlib.import_module(
        "apps.obligations.migrations.0005_seed_national_holidays",
    )
    migration.seed_from_global_registry()


@pytest.fixture(autouse=True)
def _seeded_checklist_templates(request: pytest.FixtureRequest) -> None:
    """Restore the onboarding templates that a transactional test truncates away.

    `create_default_checklist` copies from this table on every client registration,
    and an empty table does not raise: it produces a client with an empty checklist.
    That reads as "nothing is blocked" — which is a valid-looking answer, so the
    onboarding queue would report all clear while asserting nothing at all.

    The data migration's own seed function is reused, then `0005`'s follow-up is
    replayed so the two items that require e-CAC access keep saying so.
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    template = django_apps.get_model("clients", "OnboardingItemTemplate")
    if template.objects.exists():
        return
    seed_migration = importlib.import_module(
        "apps.clients.migrations.0004_seed_checklist_templates",
    )
    seed_migration.seed(django_apps, None)
    ecac_migration = importlib.import_module(
        "apps.clients.migrations.0005_readiness_and_govbr_trust",
    )
    ecac_migration.mark_ecac_items(django_apps, None)


@pytest.fixture(autouse=True)
def _armed_scheduler_heartbeat(request: pytest.FixtureRequest) -> None:
    """Restore the heartbeat row that a transactional test truncates away.

    Without it `/healthz` answers 503 for every test that follows one, because a
    missing row is deliberately read as "beat has never started" rather than as
    "not applicable".
    """
    if not _wants_database(request):
        return
    request.getfixturevalue("db")
    heartbeat = django_apps.get_model("obligations", "SchedulerHeartbeat")
    if heartbeat.objects.exists():
        return
    migration = importlib.import_module(
        "apps.obligations.migrations.0007_arm_scheduler_heartbeat",
    )
    migration.arm(django_apps, None)


@pytest.fixture(autouse=True)
def _empty_rate_limit_buckets() -> Iterator[None]:
    """Start every test with empty rate-limit buckets.

    The cache is in-process and outlives an individual test, so without this a suite
    that logs in repeatedly would start returning 429 partway through and the failure
    would look like a bug in whatever test happened to be running.
    """
    cache.clear()
    yield
    cache.clear()
