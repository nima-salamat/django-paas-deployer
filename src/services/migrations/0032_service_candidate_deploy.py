from django.db import migrations, models
import django.db.models.deletion
from django.utils.translation import gettext_lazy as _


class Migration(migrations.Migration):
    dependencies = [
        ("services", "0031_service_process_replicas"),
        ("deploy", "0036_repair_deploy_intent_schema_drift"),
    ]

    operations = [
        migrations.AddField(
            model_name="service",
            name="candidate_deploy",
            field=models.ForeignKey(
                blank=True,
                help_text=_("User-selected deployment candidate. This is not the active runtime release."),
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="candidate_for_services",
                to="deploy.deploy",
                verbose_name=_("Candidate Deploy"),
            ),
        ),
    ]
