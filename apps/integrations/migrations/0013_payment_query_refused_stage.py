# AXRM-045: records the step at which admission refused a consultation's page,
# and whether it refused a retry.

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.exceptions import IrreversibleError


def refuse_reverse_with_stages(
    _apps: Apps | None, editor: BaseDatabaseSchemaEditor
) -> None:
    """Refuse to drop a recorded stage or retry: forward repair keeps them (A11).

    Writes are locked out first, so no stage lands between this check and the
    column drop that follows in the same transaction. It reads every firm's rows
    on the migration connection (app_migrator holds BYPASSRLS).
    """
    # CROSS_TENANT_OK: the rollback guard reads every firm's consultations on purpose.
    with editor.connection.cursor() as cursor:
        cursor.execute("LOCK TABLE integrations_paymentquery IN SHARE MODE")
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM integrations_paymentquery "
            "WHERE refused_stage <> '' OR refused_retry)"
        )
        (recorded,) = cursor.fetchone()
    if recorded:
        message = (
            "integrations.0013 cannot be reversed while a consultation records "
            "its refused stage: use forward repair, with the columns kept."
        )
        raise IrreversibleError(message)


class Migration(migrations.Migration):
    dependencies = [
        ("integrations", "0012_sitfis_issue_reason"),
    ]

    operations = [
        migrations.AddField(
            model_name="paymentquery",
            name="refused_stage",
            field=models.CharField(
                blank=True,
                choices=[
                    ("reserva", "Reserva"),
                    ("claim", "Claim"),
                    ("envio", "Envio"),
                ],
                default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="paymentquery",
            name="refused_retry",
            field=models.BooleanField(default=False),
        ),
        # On reverse this runs first, while both columns still exist.
        migrations.RunPython(migrations.RunPython.noop, refuse_reverse_with_stages),
    ]
