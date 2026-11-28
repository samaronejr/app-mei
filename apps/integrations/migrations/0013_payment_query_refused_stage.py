# AXRM-045: records the step at which admission refused a consultation's page.

from django.db import migrations, models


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
    ]
