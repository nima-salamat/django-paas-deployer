from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("services", "0032_service_candidate_deploy")]

    operations = [
        migrations.AddField(
            model_name="volume",
            name="requested_enforcement_mode",
            field=models.CharField(
                choices=[
                    ("MONITORED_ONLY", "Monitor usage only"),
                    ("HARD_ENFORCED", "Enforce a hard quota"),
                ],
                default="MONITORED_ONLY",
                help_text="Hard enforcement is rejected unless the configured storage backend can guarantee it.",
                max_length=20,
                verbose_name="Requested Storage Enforcement",
            ),
        ),
    ]
