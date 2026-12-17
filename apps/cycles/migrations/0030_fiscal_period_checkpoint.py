"""Keep period inputs on the firm-only companion, never the portal request."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("cycles", "0029_merge_a1")]

    operations = [
        migrations.AddField(
            model_name="requestinternal",
            name="period_checkpoint",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
