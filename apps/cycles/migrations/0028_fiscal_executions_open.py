"""AXRM-022 22-07a: a fiscal execution marker can be stored.

Drops cycles 0026's execution check, the last of its two. Nothing is rewritten.
Reversal restores the check only while no fiscal marker exists: the guard runs first,
and an existing marker stops it and is retained.
"""

from django.apps import registry as app_registry
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.exceptions import IrreversibleError


def refuse_reverse_with_fiscal_markers(
    apps: app_registry.Apps, _editor: BaseDatabaseSchemaEditor | None
) -> None:
    """Never restore the closed check over a stored fiscal execution marker."""
    # CROSS_TENANT_OK: any firm's fiscal execution marker forbids closing the kind again.
    if (
        apps.get_model("cycles", "ActionExecution")
        ._base_manager.filter(action_kind="fiscal_manifestation")
        .exists()
    ):
        message = "Fiscal executions exist; retain them and use forward repair."
        raise IrreversibleError(message)


class Migration(migrations.Migration):
    dependencies = [("cycles", "0027_fiscal_proposals_open")]

    # Reversed last to first: the guard runs before the check could return.
    operations = [
        migrations.RemoveConstraint(
            model_name="actionexecution", name="actionexecution_fiscal_closed"
        ),
        migrations.RunPython(
            migrations.RunPython.noop, refuse_reverse_with_fiscal_markers
        ),
    ]
