"""AXRM-045: persist the bound on grants abandoned before dispatch."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("integrations", "0014_operator_alerts_serpro_hold")]

    operations = [
        migrations.AddField(
            model_name="providercall",
            name="abandoned_leases",
            field=models.PositiveIntegerField(default=0),
        ),
    ]
