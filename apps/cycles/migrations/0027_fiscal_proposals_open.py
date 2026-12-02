"""AXRM-022 22-06a: a fiscal proposal can be stored; every reader refuses it.

Drops cycles 0026's proposal check only: the execution check stays until 22-07.
Nothing is rewritten. Reversal restores the check only while no fiscal proposal
exists: the guard runs first, and an existing proposal stops it and is retained.
"""

from django.apps import registry as app_registry
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.exceptions import IrreversibleError


def refuse_reverse_with_fiscal_proposals(
    apps: app_registry.Apps, _editor: BaseDatabaseSchemaEditor | None
) -> None:
    """Never restore the closed check over a stored fiscal proposal."""
    # CROSS_TENANT_OK: any firm's stored fiscal proposal forbids closing the kind again.
    if (
        apps.get_model("cycles", "ActionProposal")
        ._base_manager.filter(action_kind="fiscal_manifestation")
        .exists()
    ):
        message = "Fiscal proposals exist; retain them and use forward repair."
        raise IrreversibleError(message)


class Migration(migrations.Migration):
    dependencies = [("cycles", "0026_fiscal_kind_closed")]

    # Reversed last to first: the guard runs before the check could return.
    operations = [
        migrations.RemoveConstraint(
            model_name="actionproposal", name="actionproposal_fiscal_closed"
        ),
        migrations.RunPython(
            migrations.RunPython.noop, refuse_reverse_with_fiscal_proposals
        ),
    ]
