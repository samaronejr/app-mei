"""App configuration for provider connections, links and their guards."""

import importlib

from django.apps import AppConfig
from django.core.checks import register


class IntegrationsConfig(AppConfig):
    """Own provider connections and client links; register the settings guard."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.integrations"

    def ready(self) -> None:
        """Attach the settings guard, the issue reasons and the sweep rule."""
        from apps.cycles.effects.build import FISCAL_EFFECTS  # noqa: PLC0415
        from apps.cycles.effects.manifest import ActionKind  # noqa: PLC0415
        from apps.cycles.openers import (  # noqa: PLC0415
            TENANT_EVALUATORS,
            TENANT_SETTLEMENTS,
        )
        from apps.cycles.services.exceptions import (  # noqa: PLC0415
            register_exception_reason,
        )
        from apps.integrations.authority import (  # noqa: PLC0415
            REASONS,
            evaluate_provider_conditions,
        )
        from apps.integrations.budget_alerts import (  # noqa: PLC0415
            REASONS as BUDGET_REASONS,
        )
        from apps.integrations.checks import check_provider_settings  # noqa: PLC0415
        from apps.integrations.focus import (  # noqa: PLC0415
            ciencia_binding,
            ciencia_policy,
            ciencia_work,
        )
        from apps.integrations.focus.capture import (  # noqa: PLC0415
            FAILURE_REASON,
        )
        from apps.integrations.focus.capture import (  # noqa: PLC0415
            REASON as CAPTURE_REASON,
        )
        from apps.integrations.focus.registration import (  # noqa: PLC0415
            register_focus_operations,
        )
        from apps.integrations.serpro import pgmei_qualification  # noqa: PLC0415
        from apps.integrations.serpro.payments import (  # noqa: PLC0415
            REASONS as PAYMENT_REASONS,
        )
        from apps.integrations.serpro.pgmei import (  # noqa: PLC0415
            REASONS as GUIDE_REASONS,
        )
        from apps.integrations.serpro.pgmei import (  # noqa: PLC0415
            evaluate_guide_conditions,
        )
        from apps.integrations.serpro.registration import (  # noqa: PLC0415
            register_serpro_operations,
        )
        from apps.integrations.serpro.sitfis import (  # noqa: PLC0415
            REASONS as SITFIS_REASONS,
        )
        from apps.integrations.serpro.work import (  # noqa: PLC0415
            REASONS as SERPRO_REASONS,
        )
        from apps.integrations.serpro.work import (  # noqa: PLC0415
            evaluate_termo_conditions,
        )
        from apps.obligations.fiscal_ingest import HEAD_OBSERVERS  # noqa: PLC0415

        register(check_provider_settings)
        reasons = (
            REASONS
            | BUDGET_REASONS
            | SERPRO_REASONS
            | PAYMENT_REASONS
            | GUIDE_REASONS
            | SITFIS_REASONS
        )
        for code, reason in reasons.items():
            register_exception_reason(code, reason)
        register_exception_reason(FAILURE_REASON, CAPTURE_REASON)
        TENANT_EVALUATORS.extend(
            (evaluate_provider_conditions, evaluate_termo_conditions)
        )
        TENANT_SETTLEMENTS.append(evaluate_guide_conditions)
        register_serpro_operations()
        register_focus_operations()
        ciencia_policy.register()
        register_exception_reason(ciencia_work.FOLLOW_UP, ciencia_work.REASON)
        FISCAL_EFFECTS[ActionKind.FISCAL_MANIFESTATION] = ciencia_binding
        HEAD_OBSERVERS["ciencia"] = ciencia_work.refresh_fiscal_dates
        # Registers the `pagtoweb` qualification scenario (todo 13's extension point).
        import apps.integrations.serpro.pagtoweb_qualification  # noqa: F401, PLC0415

        pgmei_qualification.register()

        # AXRM-016: the SITFIS worker task and the `sitfis` qualification scenario
        # (todo 13's extension point) register on import.
        # AXRM-019: the Focus `empresa_status` qualification scenario.
        for module in (
            "apps.integrations.serpro.sitfis_qualification",
            "apps.integrations.serpro.sitfis_tasks",
            "apps.integrations.focus.qualification",
            "apps.integrations.focus.tasks",
            "apps.integrations.focus.capture_qualification",
            "apps.integrations.focus.ciencia_qualification",
        ):
            importlib.import_module(module)
