"""Give federal work recovery its own per-firm client cursor."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("delivery", "0009_federal_sweep_cursors")]

    operations = [
        migrations.AddField(
            model_name="automationpause",
            name="federal_resume_cursor",
            field=models.UUIDField(blank=True, null=True),
        ),
    ]
