"""Settings shared by every environment.

Subdomain tenancy (``<slug>.example.com``) drives the host and cookie policy here.
Cookies are deliberately HOST-ONLY: one subdomain per mutually-untrusted accounting
firm is exactly the deployment Django documents as unsafe for a parent-domain session
cookie, so ``SESSION_COOKIE_DOMAIN`` stays ``None`` and ``CSRF_TRUSTED_ORIGINS`` is an
explicit per-origin list rather than a wildcard.
"""

from datetime import timedelta
from pathlib import Path
from typing import Any

import django_stubs_ext
import environ
from celery.schedules import crontab, schedule
from django.core.exceptions import ImproperlyConfigured

# Makes Django's generic classes subscriptable at runtime, so shipped code can write
# ModelAdmin[Tenant] and Manager[User] rather than losing the parameter to a bare name.
django_stubs_ext.monkeypatch()

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()

_env_file = Path(env.str("DJANGO_ENV_FILE", default=str(BASE_DIR / ".env")))
if _env_file.is_file():
    environ.Env.read_env(str(_env_file))

# Read with no default so a missing value raises ImproperlyConfigured instead of
# silently falling back to something guessable.
SECRET_KEY = env.str("SECRET_KEY")

DEBUG = env.bool("DEBUG", default=False)

# A leading dot matches every subdomain, which subdomain tenant resolution needs.
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])

# Explicit per-origin entries only. A wildcard here is rejected by core.E003.
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_celery_beat",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "apps.core",
    "apps.accounts",
    "apps.automation",
    "apps.clients",
    "apps.briefing",
    "apps.cycles",
    "apps.delivery",
    "apps.fiscal",
    "apps.integrations",
    "apps.lgpd",
    "apps.obligations",
    "apps.audit",
    "apps.portal",
    "apps.authz",
    "apps.security",
    "apps.tenants",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Registered this far out so its RESPONSE phase runs near the end of the chain and
    # therefore covers responses produced by inner middleware too — the 429 from the
    # rate limiter and the 403 from require_can included.
    "apps.security.csp.ContentSecurityPolicyMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "apps.portal.locale.ClientLocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # allauth refuses to start without this one, and it must follow authentication.
    "allauth.account.middleware.AccountMiddleware",
    # Before TenantMiddleware, so buffered platform events are written after that
    # transaction resolves. A login failure is recorded by a request whose own
    # writes are rolled back, and the audit row has to outlive them.
    "apps.audit.middleware.PlatformEventMiddleware",
    # Also before TenantMiddleware, and for the same reason turned the other way:
    # inside that transaction, the rollback on a failed request would erase the
    # Marco Civil access record for exactly the request an investigation wants.
    "apps.audit.middleware.AccessLogMiddleware",
    # Same reason as AccessLog: a request answered under a support grant writes
    # its dual audit row here, after the tenant transaction resolves — a denied
    # or failed support request is exactly the one the owner must still see.
    "apps.audit.middleware.SupportRequestAuditMiddleware",
    # Before TenantMiddleware: whether an account must carry a second factor is a
    # property of the account, not of the firm it is visiting, so it is settled
    # without resolving a tenant or opening the tenant transaction.
    "apps.accounts.middleware.MFAEnforcementMiddleware",
    # Immediately after MFAEnforcementMiddleware, and the three that follow are one
    # ordered group enforced at startup by core.E005/E006/E007.
    #
    # The dispatcher precedes PortalMiddleware because _is_non_atomic in both portal
    # and tenant middleware resolves against request.urlconf; a dispatcher running
    # later would have them decide transaction behaviour from ROOT_URLCONF.
    "apps.portal.middleware.HostDispatchMiddleware",
    # INSIDE MFAEnforcementMiddleware, never outside it. Outside, _must_enrol runs
    # within the portal transaction, where requires_mfa() reads tenants_membership and
    # is_mfa_enabled() reads mfa_authenticator — app_portal holds SELECT on neither, so
    # every authenticated portal request would die with permission denied. Being inside
    # SessionMiddleware matters for the same reason: django_session is written in its
    # response phase, after COMMIT, in autocommit as app_runtime.
    "apps.portal.middleware.PortalMiddleware",
    # After AuthenticationMiddleware: tenant resolution reads request.user to check
    # membership, and running earlier would make that check pass for everyone.
    # After PortalMiddleware, which no-ops it on portal hosts.
    "apps.tenants.middleware.TenantMiddleware",
    # After TenantMiddleware: the authenticated limits are keyed on
    # (tenant_id, user_id), and the tenant is not resolved before then. The
    # credential limits deliberately ignore the tenant — see apps.security.
    "apps.security.middleware.RateLimitMiddleware",
    # Inner, so its tenant_context nests inside the one TenantMiddleware opened
    # with an empty GUC on the platform host. It spans get_response, and therefore
    # the template rendering Django performs inside it — wrapping only
    # ModelAdmin.get_queryset would evaluate the lazy changelist after the block
    # exited and render an empty page instead of raising.
    "apps.tenants.admin_middleware.AdminTenantMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# The console lives here and nowhere else: AdminTenantMiddleware 404s it on any
# firm's subdomain, where it would inherit that firm's cookie scope.
ADMIN_PATH_PREFIX = "/admin/"

ROOT_URLCONF = "config.urls"

TEMPLATES: list[dict[str, Any]] = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ATOMIC_REQUESTS is a PER-DATABASE key, never a module-level setting. Writing it at
# module level makes settings.ATOMIC_REQUESTS report True while the connection keeps
# False, so views are never wrapped and every 4xx path commits partial writes. Assert
# it via connections["default"].settings_dict, which core.E001 does.
DATABASES: dict[str, dict[str, Any]] = {"default": env.db("DATABASE_URL")}
DATABASES["default"]["CONN_MAX_AGE"] = env.int("CONN_MAX_AGE", default=60)
DATABASES["default"]["ATOMIC_REQUESTS"] = True

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Declared before the first migration exists. Swapping it later is a known trap, and
# T-016 configures allauth for email-only login, which auth.User cannot do without
# auto-generating throwaway usernames.
AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# The origin invitation and data-subject links point at. Those flows are platform
# level, not firm level: an invitee has no membership yet, so a link on the firm's
# own subdomain would be refused by TenantMiddleware for exactly its recipient.
# How many reverse proxies this deployment actually controls. 0 means X-Forwarded-For
# is not trusted at all, which is the safe default: a spoofable client address turns
# every per-IP control into decoration.
TRUSTED_PROXY_COUNT = env.int("TRUSTED_PROXY_COUNT", default=0)

PLATFORM_URL = env.str("PLATFORM_URL", default="http://localhost:8000")
DEFAULT_FROM_EMAIL = env.str("DEFAULT_FROM_EMAIL", default="nao-responda@localhost")
# The named encarregado (DPO) required by LGPD art. 41. docs/lgpd.md carries the
# name and the escalation path; this is where rights requests are delivered.
LGPD_ENCARREGADO_EMAIL = env.str(
    "LGPD_ENCARREGADO_EMAIL", default="encarregado@localhost"
)
SERVER_EMAIL = DEFAULT_FROM_EMAIL

LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

# Email is the only identifier: accounts.User has no username column, so any other
# login method would authenticate against a field that does not exist.
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_ADAPTER = "apps.accounts.adapter.InvitationOnlyAccountAdapter"
# Left at allauth's "username" default, this raises AttributeError the first time any
# allauth template renders a user's display name.
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_USER_MODEL_EMAIL_FIELD = "email"
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_UNIQUE_EMAIL = True
# Keeps signup, password reset and login from answering "does this address exist
# here?" — which would enumerate the client list of every firm on the platform.
ACCOUNT_PREVENT_ENUMERATION = True
ACCOUNT_SESSION_REMEMBER = False
ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = True

# URL names whose URL-PATH segments carry bearer credentials. This registry covers
# URL-path credentials ONLY. It does not cover POST-body secrets such as passwords,
# MFA codes or reset keys submitted in a form, and it does not cover signup.
CREDENTIAL_BEARING_URL_NAMES = [
    "invite-accept",
    "portal-invite-accept",
    "account_confirm_email",
    "account_reset_password_from_key",
]

# Dynamic path parameters that are identifiers rather than credentials. Every entry
# carries its decision here so the resolver guard cannot grow an invisible allow-list.
CREDENTIAL_ROUTE_EXEMPTIONS = {
    "account-export-detail": (
        "AXR1-022. The UUID identifies a private account archive; a live owner "
        "seat, account capability and tenant RLS authorize access."
    ),
    "account-export-download": (
        "AXR1-022. The UUID is not a bearer credential. Owner authorization, "
        "tenant RLS, ready state and both download deadlines are required."
    ),
    "firm-retention": (
        "AXR1-022. The UUID identifies a client loaded through the owner's "
        "portfolio before calling the existing versioned legal-hold service."
    ),
    "firm-hold-release": (
        "AXR1-022. The UUID identifies a tenant/client-scoped hold; live owner "
        "authority, portfolio loading and a rendered revision authorize release."
    ),
    "admin:tenants_tenant_billing": (
        "AXR1-022. The UUID names a firm, not a credential. Active platform "
        "operator capabilities are checked before reading or updating billing."
    ),
    "member-deactivate": (
        "The <uuid:pk> is a tenant-scoped membership object id, not a bearer "
        "credential."
    ),
    "member-reactivate": (
        "The <uuid:pk> is a tenant-scoped membership object id, not a bearer "
        "credential."
    ),
    "member-review-toggle": (
        "The <uuid:pk> is a tenant-scoped membership object id the grant writes "
        "against, not a bearer credential."
    ),
    "invite-revoke": (
        "The <uuid:pk> is a tenant-scoped invitation object id, not a bearer "
        "credential."
    ),
    "portal-invite-issue": (
        "The <uuid:pk> is a tenant-scoped client object id and does not authorize "
        "invitation issuance."
    ),
    "client-detail": (
        "The <uuid:pk> is a tenant-scoped client object id, not a bearer credential."
    ),
    "client-edit": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-setup": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-engagement-create": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-engagement-edit": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-tax-profile": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-contact-create": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-contact-edit": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-contact-invite": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-assignment-add": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-assignment-remove": (
        "AXR1-007. Every <uuid:...> here is a tenant-scoped object id (client, and "
        "engagement/contact/assignment of that client) resolved through the actor's "
        "portfolio and 404 otherwise; none is a bearer credential."
    ),
    "client-import-batch": (
        "AXR1-007. The <uuid:batch_pk> is a tenant-scoped import batch id behind "
        "RLS and the firm-wide import gate; it is not a bearer credential."
    ),
    "client-import-commit": (
        "AXR1-007. The <uuid:batch_pk> is a tenant-scoped import batch id behind "
        "RLS and the firm-wide import gate; it is not a bearer credential."
    ),
    "client-import-rollback": (
        "AXR1-007. The <uuid:batch_pk> is a tenant-scoped import batch id behind "
        "RLS and the firm-wide import gate; it is not a bearer credential."
    ),
    "client-import-errors": (
        "AXR1-007. The <uuid:batch_pk> is a tenant-scoped import batch id behind "
        "RLS and the firm-wide import gate; it is not a bearer credential."
    ),
    "cycle-detail": (
        "The UUID is a cycle object id, not a bearer credential; portfolio loading, "
        "capability checks and tenant RLS authorize every request."
    ),
    "client-authority-action": (
        "AXRM-008. The UUID names a client resolved through the actor's portfolio "
        "(404 otherwise); `service` is a catalog slug and `action` one of three "
        "verbs. None authorizes anything: fiscal.authority.manage does."
    ),
    "client-federal-payments-section": (
        "AXRM-015. The UUID names a client resolved through the actor's portfolio "
        "(404 otherwise) and `periodo` is a validated AAAA-MM competence; the read "
        "renders only that client's own consultations and payments. Neither "
        "authorizes anything: clients.view_assigned does."
    ),
    "cycle-federal-payments-section": (
        "AXRM-015. The UUID names a cycle resolved through the actor's portfolio "
        "(load_cycle, 404 otherwise); client and competence come from that cycle. "
        "It authorizes nothing: clients.view_assigned does."
    ),
    "client-federal-payments-consult": (
        "AXRM-015. The UUID names a client resolved through the actor's portfolio "
        "(404 otherwise). It authorizes nothing: fiscal.checks.run and the "
        "federal_checks flag do, rechecked under the client lock."
    ),
    "client-federal-payment-receipt": (
        "AXRM-015. A portfolio-resolved client UUID and the UUID of one of that "
        "client's payments (404 otherwise). Neither authorizes anything: "
        "fiscal.checks.run does, rechecked again by the worker before any call."
    ),
    "cycle-open": (
        "The UUID names a client resolved through the actor's portfolio; it does "
        "not authorize creation, which requires the cycle operation capability."
    ),
    "portal-cycle-detail": (
        "The UUID names a cycle, not a bearer credential. Authentication and "
        "RESTRICTIVE portal client RLS authorize the base-table SELECT."
    ),
    "cycle-das-guide": (
        "AXRM-017. The UUID names a cycle loaded through the actor's portfolio "
        "(404 outside it); das.generate, eligibility, flags, pauses and the budget "
        "are re-checked by the queued task before any provider call."
    ),
    "cycle-request-action": (
        "The UUID names a cycle loaded through the actor's portfolio; every request "
        "command re-checks scope, version and capability inside the row lock."
    ),
    "cycle-exception-action": (
        "AXR1-014. The UUID names an exception whose cycle is loaded through the "
        "actor's portfolio (404 outside it); every command re-checks scope, version "
        "and capability inside the row lock."
    ),
    "approval-card": (
        "AXR1-015. The UUID identifies frozen effects, not a bearer credential. "
        "Authentication, tenant RLS and live portfolio scope protect the card; "
        "decision commands recheck capability and version under their locks."
    ),
    "ciencia-conclusive-resolution": (
        "AXRM-022. The UUID and NF-e key identify private follow-up evidence. "
        "Login, tenant RLS, live portfolio scope and cycles.operate authorize the "
        "command; client, cycle, exception and version checks repeat under locks. "
        "This records an external event and never authorizes a provider request."
    ),
    "ciencia-xml-import": (
        "AXRM-022. The cycle UUID and received key identify a private XML import. "
        "Login, tenant RLS, live portfolio scope and cycles.operate protect it. "
        "The scanned XML must match the key, recipient, period and selected "
        "environment; scope repeats before registration. No provider call is made."
    ),
    "ciencia-record-detail": (
        "AXRM-022. The UUID identifies a private recovery record, not a credential. "
        "A live firm session, tenant RLS and the actor's client portfolio protect "
        "the record even when its original proposal and cycle no longer exist."
    ),
    "ciencia-record-resolution": (
        "AXRM-022. The UUID identifies a private recovery duty, not a credential. "
        "Login, tenant RLS, live client portfolio scope and cycles.operate protect "
        "the command; scope, capability and version repeat under locks. "
        "It records external evidence and never sends a provider request."
    ),
    "proposal-create": (
        "AXR1-015. The UUID identifies a cycle loaded through the actor's portfolio. "
        "Creating a proposal requires the live action capability and locked version."
    ),
    "portal-publication-detail": (
        "AXR1-016. The UUID identifies a publication, not a bearer credential. "
        "Authentication, the publication capability and RESTRICTIVE portal client "
        "RLS protect its contents and the authenticated user's exact-digest receipt."
    ),
    "portal-publication-download": (
        "AXR1-016. The UUIDs identify a publication and selected evidence link, not "
        "bearer credentials. Authentication, transfer capability and client RLS "
        "precede frozen revision/hash checks and the app-mediated download."
    ),
    "publication-withdraw": (
        "AXR1-016. The UUID identifies a publication loaded through the actor's "
        "portfolio, not a bearer credential. The live capability and locked version "
        "authorize only creation of a new withdrawal proposal requiring approval."
    ),
    "cycle-reopen": (
        "AXR1-018. Staff session, cycles.reopen and completion-proposal authority "
        "are required. The cycle UUID is resolved through visible_clients by "
        "load_cycle; the domain command rechecks capability and version under lock "
        "and creates a proposal requiring a separate approver."
    ),
    "evidence-index": (
        "AXR1-018. Staff session and evidence.export are required. The cycle UUID "
        "is resolved through visible_clients by load_cycle; historical generations "
        "remain confined to that cycle, and index/export commands recheck the "
        "authorized scope and rendered version under lock."
    ),
    "evidence-export-detail": (
        "AXR1-018. Staff session and evidence.export are required. The export UUID "
        "identifies one cycle-bound record; load_export and load_cycle resolve its "
        "client through visible_clients before returning its state metadata."
    ),
    "evidence-export-download": (
        "AXR1-018. Staff session and evidence.export are required. The export UUID "
        "is scoped through load_export, load_cycle and visible_clients. Only a ready, "
        "unexpired archive yields an authorized storage descriptor; the byte-only "
        "iterator has no ORM access and the UUID itself grants no download authority."
    ),
    "briefing-delete-view": (
        "AXR1-019. The UUID identifies a personal SavedView, not a bearer credential. "
        "A firm-side authenticated session, live capability, tenant RLS and the "
        "requesting user's ownership are required; another user's or tenant's id "
        "is 404. Deletion checks the rendered version under the row lock."
    ),
    "bulk-detail": (
        "AXR1-020. The UUID identifies a firm-private bulk snapshot, not a bearer "
        "credential. Session, bulk capability and full portfolio scope authorize "
        "access; commands also bind the locked operation version."
    ),
    "bulk-progress": (
        "AXR1-020. The UUID identifies a private bulk operation. Every progress "
        "request rechecks the session, bulk capability and snapshot portfolio."
    ),
    "bulk-report-csv": (
        "AXR1-020. The UUID identifies a private bulk operation, not a download "
        "credential. Session, bulk capability and portfolio authorize its item CSV."
    ),
    "portal-request-detail": (
        "The UUID names an evidence request, not a bearer credential. "
        "Authentication and RESTRICTIVE portal client RLS authorize the SELECT."
    ),
    "portal-request-upload": (
        "The UUID names an evidence request, not a bearer credential. RLS hides "
        "another client's request (404) and the composite key refuses the link."
    ),
    "staff-document-download": (
        "AXR1-012. The UUID names a document, not a bearer credential: the client is "
        "loaded through the actor's portfolio (404 outside it), tenant RLS scopes the "
        "row, and the intake state decides whether any byte is served."
    ),
    "document-review": (
        "AXR1-013. The UUID names a submission (evidence link), not a bearer "
        "credential: cycles.review gates the route, the client is loaded through the "
        "actor's portfolio (404 outside it) and the decision is version-checked."
    ),
    "document-preview": (
        "AXR1-013. The UUID names a submission, not a bearer credential: portfolio "
        "scope (404 outside it), then only a clean intake is served, sandboxed."
    ),
    "playbook-detail": (
        "The <uuid:pk> is a tenant-scoped playbook object id, not a bearer credential."
    ),
    "playbook-editor": (
        "The <uuid:pk>/<int:number> pair is a tenant-scoped playbook version, "
        "not a bearer credential."
    ),
    "playbook-retire": (
        "The <uuid:pk> is a tenant-scoped playbook object id, not a bearer credential."
    ),
    "portal-document-download": (
        "apps/obligations/models/documents.py:13 says storage_key carries no "
        "authorization meaning; apps/portal/views.py:513 requires login, a capability "
        "check and an RLS-authorized row lookup before storage is touched. It is an "
        "opaque identifier, not a bearer credential."
    ),
    "admin:*": (
        "Namespace policy: only Django admin routes whose dynamic parameters are "
        "app_label, content_type_id, object_id or its catch-all URL are exempt. The "
        "admin is staff-only, behind AdminTenantMiddleware, and those object ids are "
        "not bearer credentials."
    ),
    "firm-suporte-approve": (
        "AXR1-023. The UUID identifies a support grant row inside the firm's own "
        "settings page; a live owner seat and the row's pending state decide the "
        "transition, so the id names the object, not a credential."
    ),
    "firm-suporte-revoke": (
        "AXR1-023. The UUID identifies a support grant row inside the firm's own "
        "settings page; a live owner seat decides revocation, so the id names the "
        "object, not a credential."
    ),
    "firm-suporte-trilha": (
        "AXR1-023. The UUID identifies a support grant row inside the firm's own "
        "settings page; a live owner seat and tenant RLS scope the audit trail, "
        "so the id names the object, not a credential."
    ),
}

# WebAuthn is out of scope for this phase. Recovery codes are on so that losing a
# phone is a support conversation rather than an account loss.
MFA_SUPPORTED_TYPES = ["totp", "recovery_codes"]
MFA_TOTP_ISSUER = env.str("MFA_TOTP_ISSUER", default="app-mei")

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
        ),
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "pt-br"
TIME_ZONE = "America/Sao_Paulo"
USE_TZ = True
USE_I18N = True
DECIMAL_SEPARATOR = ","
THOUSAND_SEPARATOR = "."
LOCALE_PATHS = [BASE_DIR / "locale"]

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# `static/` holds the build output — the compiled Tailwind stylesheet and the vendored
# HTMX and Alpine bundles — and belongs to no app, so it needs an explicit source
# entry. `staticfiles/` above is collectstatic's destination and must stay separate.
STATICFILES_DIRS = [BASE_DIR / "static"]
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Annotated because prod.py replaces the default backend with one that carries an
# OPTIONS mapping; inferred from this literal alone the value type would be str.
STORAGES: dict[str, dict[str, Any]] = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# HOST-ONLY cookies. `None` is load-bearing: a parent-domain cookie would let any
# attacker-controlled *.example.com origin set a sessionid for the whole domain, and
# RFC 6265 gives Django no way to tell which host set it.
SESSION_COOKIE_DOMAIN = None
CSRF_COOKIE_DOMAIN = None
SESSION_COOKIE_HTTPONLY = True
# The CSRF token is read from {% csrf_token %}, never from JavaScript, so the cookie
# can be HttpOnly. This blocks token theft from a sibling-subdomain XSS.
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_PATH = "/"
CSRF_COOKIE_PATH = "/"
# A refused CSRF check (a stale tab, since signing in rotates the secret) answers the
# pt-BR refusal layout with a way back and Sair instead of Django's English page. The
# check itself is unchanged (AXR1-059).
CSRF_FAILURE_VIEW = "apps.core.refusal.csrf_failure"

X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin"

REDIS_URL = env.str("REDIS_URL", default="redis://localhost:6379/0")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    },
}

# Read from settings so a deployment can tighten them without a code change. Credential
# counters are NEVER tenant-keyed: credentials are platform-global, so rotating the Host
# header must not mint another allowance.
RATELIMIT_LOGIN_EMAIL = env.str("RATELIMIT_LOGIN_EMAIL", default="5/m")
RATELIMIT_RESET_REQUEST_EMAIL = env.str(
    "RATELIMIT_RESET_REQUEST_EMAIL",
    default="5/m",
)
RATELIMIT_DSR_EMAIL = env.str("RATELIMIT_DSR_EMAIL", default="5/m")
RATELIMIT_INVITE_ACCEPT_IP = env.str("RATELIMIT_INVITE_ACCEPT_IP", default="5/m")
RATELIMIT_PORTAL_INVITE_ACCEPT_IP = env.str(
    "RATELIMIT_PORTAL_INVITE_ACCEPT_IP",
    default="5/m",
)
RATELIMIT_MFA_AUTHENTICATE_IP = env.str(
    "RATELIMIT_MFA_AUTHENTICATE_IP",
    default="5/m",
)
RATELIMIT_RESET_FROM_KEY_IP = env.str(
    "RATELIMIT_RESET_FROM_KEY_IP",
    default="5/m",
)
RATELIMIT_LOGIN_IP = env.str("RATELIMIT_LOGIN_IP", default="20/m")
RATELIMIT_WRITE = env.str("RATELIMIT_WRITE", default="60/m")
RATELIMIT_READ = env.str("RATELIMIT_READ", default="120/m")

# Every route below receives its own counter and the unchanged `login-ip` 20/m
# umbrella. Endpoint identity is present in both the group and the key prefix. The
# former shared `login-email` / `email:unknown` acceptance is superseded: the isolation
# suite now exhausts every ordered pair among the four address-less routes without one
# refusing the other. The old claim that the IP bucket never fires there is superseded
# too: six requests to one route reach its 5/m per-IP counter, while twenty requests
# spread below every route threshold are served and the twenty-first is refused by the
# aggregate umbrella.
#
# Address-less routes remain per-IP. A submitted address is caller-invented, and a token
# digest is worse because arbitrary fake-token rotation would mint buckets. The invalid
# token test rotates six credentials from one IP and sees the sixth refused.
#
# Address-bearing routes deliberately use three independent 5/m counters. This is
# additive on the per-IP axis and NOT additive on the per-address axis: one address's
# combined login, reset-request, and DSR allowance rises from 5/m to 15/m. Password
# guessing remains 5/m in `login-email`, and the unchanged 20/m umbrella binds address
# rotation. In exchange, DSR or reset submissions naming a victim no longer consume the
# victim's login allowance.
RATELIMIT_PUBLIC_POST_URL_NAMES = [
    "account_login",
    "account_reset_password",
    "account_reset_password_from_key",
    "mfa_authenticate",
    "dsr-submit",
    "invite-accept",
    "portal-invite-accept",
]


CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# Sweeps in this product are idempotent fiscal jobs. Losing one silently is worse than
# running it twice, so a task is acknowledged only after it completes and is requeued
# when a worker dies mid-flight.
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_TASK_TIME_LIMIT = env.int("CELERY_TASK_TIME_LIMIT", default=600)
CELERY_TASK_SOFT_TIME_LIMIT = env.int("CELERY_TASK_SOFT_TIME_LIMIT", default=540)
# Store UTC, schedule in Brazilian local time.
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True

# Six months, per the Marco Civil access-log duty. A ceiling, not a floor: keeping
# longer converts a compliance obligation into a standing liability.
ACCESS_LOG_RETENTION_DAYS = env.int("ACCESS_LOG_RETENTION_DAYS", default=180)

# Infrastructure traffic, not a person reaching personal data. The liveness probe
# in particular is declared non_atomic_requests so a database blip cannot restart a
# healthy process, and logging it would put that dependency straight back.
#
# MEDIA_URL is NOT here, and its absence is the control. For a fiscal document vault,
# downloads are precisely the events an investigation asks for -- who fetched which
# client's evidence, and when -- so exempting the media prefix would have excluded the
# Marco Civil access log's most important rows by construction, silently, before the
# vault existed to notice. Nothing serves /media/ either, asserted separately: the two
# together mean the only route to a document's bytes is the portal view, which logs.
ACCESS_LOG_EXEMPT_PREFIXES = ["/healthz", "/readyz", "/versionz", STATIC_URL]

# V3. The portal serves document bytes from memory, never as a StreamingHttpResponse:
# PortalMiddleware refuses one, because its iterator would be consumed after the role
# and
# both GUCs are gone and would yield nothing. Buffering makes the cap load-bearing.
#
# The arithmetic, because the box is the binding constraint rather than a formality. The
# web container is limited to 400 MiB (docker-compose.prod.yml), NOT the host's 954 MiB,
# and gunicorn runs gthread with 2 workers x 2 threads = 4 concurrent slots. So the
# worst
# case is 4 x 10 MiB = 40 MiB, about a tenth of the limit that actually kills the
# process
# -- and an in-memory response can hold the payload twice, fetch buffer plus response
# body, while a slow client drains it. A MEI's DAS PDF is around 100 KB, so this bounds
# the pathological case rather than the normal one.
PORTAL_DOCUMENT_MAX_BYTES = 10 * 1024 * 1024

# The ingest cap. Equal to the download cap DELIBERATELY: a document larger than what
# can
# be served would be stored and then permanently unreadable, which fails success
# criterion
# 1 silently. Django's own defaults bound only what is held in memory before spooling to
# disk, not the total, so without this an authenticated portal user can fill the
# container's filesystem -- the one direction untrusted callers fully control.
PORTAL_UPLOAD_MAX_BYTES = PORTAL_DOCUMENT_MAX_BYTES

# The global kill switch for the per-tenant feature flags in apps.core.flags. An
# entry here overrides whatever a tenant's `features` column carries, so a
# misbehaving R1 surface can be stood down platform-wide with an env var and a
# restart — no migration, no per-tenant edits. Entries are slugs from
# apps.core.flags.FEATURES; an unknown slug disables nothing, which fails safe.
AXORIM_DISABLED_FEATURES = env.list("AXORIM_DISABLED_FEATURES", default=[])

# T24 ships offline. Provider selection/DPA approval (OD-05) stays independent
# from the per-tenant ai_shadow flag and the global operational kill switch.
AI_PROVIDER = env.str("AI_PROVIDER", default="")
AI_GLOBAL_DISABLED = env.bool("AI_GLOBAL_DISABLED", default=True)
AI_REAL_DATA_APPROVED = env.bool("AI_REAL_DATA_APPROVED", default=False)
AI_MODEL = env.str("AI_MODEL", default="")
AI_API_KEY = env.str("AI_API_KEY", default="")
AI_INPUT_BRL_PER_MILLION = env.str("AI_INPUT_BRL_PER_MILLION", default="0")
AI_OUTPUT_BRL_PER_MILLION = env.str("AI_OUTPUT_BRL_PER_MILLION", default="0")
AI_SHADOW_TENANT_DAILY_CALLS = env.int("AI_SHADOW_TENANT_DAILY_CALLS", default=100)
AI_SHADOW_TENANT_DAILY_BRL = env.str("AI_SHADOW_TENANT_DAILY_BRL", default="5.00")

# The name the product shell shows a customer. "app-mei" until the new name is
# cleared for public use; the switch is this setting, never a template edit, so no
# customer-facing screen can adopt a name ahead of that decision.
PRODUCT_NAME = env.str("PRODUCT_NAME", default="app-mei")

# T12 malware scanning (S8.3). Off until OG-05 (host memory, freshclam) and OD-11
# (host upsize): while off, new uploads end in `verificacao_indisponivel` -- staff
# download only behind a warning, never re-served by the portal. On, the scan sweep
# streams each quarantined upload to clamd (INSTREAM) at CLAMD_HOST:CLAMD_PORT.
CLAMAV_ENABLED = env.bool("CLAMAV_ENABLED", default=False)
CLAMD_HOST = env.str("CLAMD_HOST", default="clamav")
CLAMD_PORT = env.int("CLAMD_PORT", default=3310)
CLAMD_TIMEOUT_SECONDS = env.float("CLAMD_TIMEOUT_SECONDS", default=30.0)

# AXRM-007 (plan A11, ADR-0008): provider kill switches and environments, every
# default closed. PROVIDERS_PAUSED is the global switch (like DELIVERY_PAUSED);
# SERPRO_PAUSED/FOCUS_PAUSED stand one provider down. Environments are one of
# fake | trial | homologacao | producao; producao is refused unless the owner's
# PROVIDER_REAL_DATA_APPROVED is True (integrations.E001 refuses the unpaused,
# unapproved combination at startup; the claim path refuses it independently).
# PROVIDER_GLOBAL_MONTHLY_CAP_BRL is a JSON object {provider: "R$ cap"}; a provider
# missing from it has no cap, which means billable calls are refused, never free.
PROVIDERS_PAUSED = env.bool("PROVIDERS_PAUSED", default=True)
SERPRO_PAUSED = env.bool("SERPRO_PAUSED", default=False)
FOCUS_PAUSED = env.bool("FOCUS_PAUSED", default=False)
SERPRO_ENVIRONMENT = env.str("SERPRO_ENVIRONMENT", default="fake")
FOCUS_ENVIRONMENT = env.str("FOCUS_ENVIRONMENT", default="fake")
PROVIDER_REAL_DATA_APPROVED = env.bool("PROVIDER_REAL_DATA_APPROVED", default=False)
PROVIDER_GLOBAL_MONTHLY_CAP_BRL = env.json(
    "PROVIDER_GLOBAL_MONTHLY_CAP_BRL", default={}
)
# AXRM-019 (INV-R11, OG-R4): `focus_company_setup` never sets a Focus receipt start
# earlier than the pilot start month (YYYY-MM; blank refuses every setup), and
# enables received NF-e only when this names the PQ-FOCUS-1 evidence id recording
# that enabling it registers no Ciencia automatically (blank refuses NF-e).
FOCUS_CAPTURE_PILOT_START_MONTH = env.str("FOCUS_CAPTURE_PILOT_START_MONTH", default="")
FOCUS_NFE_RECEBIDAS_QUALIFICATION_REF = env.str(
    "FOCUS_NFE_RECEBIDAS_QUALIFICATION_REF", default=""
)

# Closed until the operator verifies the real SMTP route and journal storage.
DELIVERY_PAUSED = env.bool("DELIVERY_PAUSED", default=True)
DELIVERY_DAILY_CAP = env.int("DELIVERY_DAILY_CAP", default=100)
RETENTION_PURGE_DRY_RUN = env.bool("RETENTION_PURGE_DRY_RUN", default=True)
ENGAGEMENT_OFFBOARDING_GRACE_DAYS = env.int(
    "ENGAGEMENT_OFFBOARDING_GRACE_DAYS", default=30
)
# Prices remain unknown until operator evidence supplies them. Missing is not zero;
# the owner sees an incomplete estimate rather than an invented monthly cost.
USAGE_UNIT_PRICES_BRL = env.json("USAGE_UNIT_PRICES_BRL", default={})
# Public readiness budgets. Pausing delivery does not hide an aging backlog.
OUTBOX_MAX_QUEUED_AGE_SECONDS = env.int("OUTBOX_MAX_QUEUED_AGE_SECONDS", default=900)
OUTBOX_MAX_DEAD_LETTERS = env.int("OUTBOX_MAX_DEAD_LETTERS", default=0)
if OUTBOX_MAX_QUEUED_AGE_SECONDS < 0 or OUTBOX_MAX_DEAD_LETTERS < 0:
    _outbox_threshold_error = "Outbox readiness thresholds must be non-negative."
    raise ImproperlyConfigured(_outbox_threshold_error)

CELERY_BEAT_SCHEDULE: dict[str, Any] = {
    "dispatch-ciencia": {
        "task": "apps.integrations.focus.tasks.dispatch_ciencia",
        "schedule": 60.0,
    },
    "capture-documents": {
        "task": "apps.integrations.focus.tasks.capture_documents",
        "schedule": schedule(timedelta(hours=1)),
    },
    "record-firm-usage": {
        "task": "apps.tenants.tasks.record_usage",
        "schedule": crontab(hour=2, minute=30),
    },
    "offboard-engagements": {
        "task": "apps.tenants.tasks.offboard_expired_engagements",
        "schedule": crontab(hour=3, minute=0),
    },
    "daily-firm-summaries": {
        "task": "apps.tenants.tasks.queue_daily_summaries",
        "schedule": crontab(hour=7, minute=0),
    },
    "dispatch-firm-outbox": {
        "task": "apps.tenants.notification_tasks.dispatch_firm_outbox",
        "schedule": 60.0,
    },
    "account-exports": {
        "task": "apps.tenants.export_tasks.sweep_account_exports",
        "schedule": 60.0,
    },
    "evidence-exports": {
        "task": "apps.cycles.export_tasks.sweep_evidence_exports",
        "schedule": 60.0,
    },
    "retention-content": {
        "task": "apps.cycles.retention_tasks.purge_expired_content",
        "schedule": crontab(hour=3, minute=45),
    },
    "resume-bulk-operations": {
        "task": "apps.cycles.tasks.resume_bulk_operations",
        "schedule": 60.0,
    },
    "dispatch-outbox": {
        "task": "apps.delivery.tasks.dispatch_outbox",
        "schedule": 60.0,
    },
    "sweep-reminders": {
        "task": "apps.delivery.tasks.sweep_reminders",
        "schedule": 300.0,
    },
    # T12: scan quarantined uploads. Minute cadence like the outbox; the per-intake
    # backoff (1-60 min, 24 h deadline) lives in `next_scan_at`, not here.
    "scan-quarantine": {
        "task": "apps.cycles.tasks.scan_quarantine",
        "schedule": 60.0,
    },
    # AXRM-005: clamd PING + VERSION for the Automações page (last success, signature
    # version). Records "switched off" while CLAMAV_ENABLED is False; never readiness.
    "ping-scanner": {
        "task": "apps.cycles.tasks.ping_scanner",
        "schedule": 300.0,
    },
    # T13: extract verified uploads, one task per document (soft time limit each).
    "extract-documents": {
        "task": "apps.cycles.tasks.extract_documents",
        "schedule": 60.0,
    },
    # T14: deterministic exception openers (overdue requests, expiring certificate
    # metadata, unknown tax profile, service without responsible), idempotent.
    "open-exceptions": {
        "task": "apps.cycles.tasks.open_deterministic_exceptions",
        "schedule": crontab(hour=6, minute=0),
    },
    # AXRM-018: one SITFIS report per client whose cycle opened this month and has
    # none yet; at most 20 clients per firm per run, inert while federal_checks is
    # off or the providers are paused.
    "federal-sitfis-monthly": {
        "task": "apps.integrations.serpro.tasks.schedule_situation_reports",
        "schedule": crontab(hour=6, minute=10),
    },
    # AXRM-015/018: from the 21st, one system PAGTOWEB consultation per client and
    # month (idempotent per month), fair across firms and clients; inert while
    # federal_checks is off or the providers are paused.
    "federal-payments-monthly": {
        "task": "apps.integrations.serpro.tasks.schedule_payment_consultations",
        "schedule": crontab(hour=6, minute=20),
    },
    # AXRM-015: a kept (paid, not yet applied) PAGTOWEB page is deleted once applied
    # or once its consultation ends; this sweep removes any left past retention.
    "purge-payment-pages": {
        "task": "apps.integrations.serpro.tasks.purge_payment_pages",
        "schedule": crontab(hour=4, minute=15),
    },
    "generate-cycles": {
        "task": "apps.cycles.tasks.generate_monthly_cycles",
        "schedule": crontab(day_of_month=1, hour=5, minute=0),
    },
    "purge-access-logs": {
        "task": "apps.audit.tasks.purge_access_logs",
        "schedule": crontab(hour=3, minute=30),
    },
    # T17: receipt submissions materialize as observations mostly via the
    # on-commit enqueue; this sweep is the idempotent floor for whatever the
    # enqueue lost. Minute cadence, same as the outbox and the quarantine scan.
    "materialize-receipt-observations": {
        "task": "apps.obligations.tasks.materialize_receipt_observations",
        "schedule": 60.0,
    },
    "purge-agent-outputs": {
        "task": "apps.automation.tasks.purge_agent_outputs",
        "schedule": crontab(hour=3, minute=45),
    },
    # Every five minutes, and /healthz alarms after fifteen. The scheduler's failure
    # mode is silence: when beat stops, no task raises and nothing reaches Sentry,
    # so the only way to detect it is to require a positive signal on a timer.
    # The literal is 300 seconds rather than an import: importing
    # apps.obligations.heartbeat here would load a model before the app registry is
    # ready. A test asserts this equals HEARTBEAT_INTERVAL, so the two cannot drift.
    "scheduler-heartbeat": {
        "task": "apps.obligations.tasks.record_scheduler_heartbeat",
        "schedule": 300.0,
    },
    # Before dawn in Brazil, so a newly entered competence month is already on the
    # queue when the first accountant opens the dashboard.
    "refresh-das-calendars": {
        "task": "apps.obligations.tasks.refresh_das_calendars",
        "schedule": crontab(hour=4, minute=0),
    },
}

LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "root": {"handlers": ["console"], "level": env.str("LOG_LEVEL", default="INFO")},
}
