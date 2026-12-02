"""AXRM-045: platform operator alerts and the SERPRO platform hold (A11).

Additive and reversible: two platform tables without tenant data, granted to
app_runtime here as every integrations table is; app_portal is granted only named
tables (roles.sql), so it reads neither.
"""

import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("integrations", "0013_payment_query_refused_stage")]

    operations = [
        migrations.CreateModel(
            name="OperatorAlert",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("code", models.CharField(max_length=48)),
                (
                    "detail_code",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                (
                    "raised_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("cleared_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("cleared_at__isnull", True)),
                        fields=("code",),
                        name="operatoralert_one_active",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("code__regex", "^[a-z0-9_]{1,48}$"),
                            ("detail_code__regex", "^[A-Za-z0-9_.-]{0,64}$"),
                        ),
                        name="operatoralert_codes_only",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="SerproPlatformHold",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, primary_key=True, serialize=False
                    ),
                ),
                ("held_since", models.DateTimeField(blank=True, null=True)),
                ("cause", models.CharField(blank=True, default="", max_length=32)),
                (
                    "provider_code",
                    models.CharField(blank=True, default="", max_length=64),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("id", 1)), name="serpro_hold_one"
                    )
                ],
            },
        ),
        migrations.RunSQL(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON integrations_operatoralert, "
            "integrations_serproplatformhold TO app_runtime; "
            "GRANT USAGE, SELECT ON SEQUENCE integrations_operatoralert_id_seq "
            "TO app_runtime;",
            "REVOKE ALL ON integrations_operatoralert, "
            "integrations_serproplatformhold FROM app_runtime;",
        ),
    ]
