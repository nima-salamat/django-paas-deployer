# Generated for Swarm runtime usage billing.
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def create_default_billing_config(apps, schema_editor):
    from django.utils import timezone

    config_model = apps.get_model("services", "ServiceBillingConfig")
    config_model.objects.get_or_create(
        key="default",
        defaults={"enabled_at": timezone.now()},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("services", "0034_volume_storage_attachments_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="service",
            name="billing_last_observed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True, help_text="Latest successful Swarm runtime snapshot applied to prepaid billing."),
        ),
        migrations.CreateModel(
            name="ServiceBillingConfig",
            fields=[
                ("key", models.CharField(default="default", editable=False, max_length=16, primary_key=True, serialize=False)),
                ("enabled_at", models.DateTimeField()),
            ],
        ),
        migrations.RunPython(
            create_default_billing_config,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.CreateModel(
            name="ServiceBillingSession",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("started_at", models.DateTimeField()),
                ("last_billed_at", models.DateTimeField()),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                ("hourly_rate", models.DecimalField(decimal_places=3, max_digits=14)),
                ("unbilled_amount", models.DecimalField(decimal_places=12, default=0, max_digits=24)),
                ("total_charged", models.DecimalField(decimal_places=3, default=0, max_digits=14)),
                ("stop_requested_at", models.DateTimeField(blank=True, null=True)),
                ("stop_task_id", models.CharField(blank=True, max_length=64, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("service", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="billing_sessions", to="services.service")),
            ],
            options={
                "ordering": ("-started_at",),
                "indexes": [
                    models.Index(fields=["ended_at", "last_billed_at"], name="svc_bill_sess_state_idx"),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="servicebillingsession",
            constraint=models.UniqueConstraint(condition=models.Q(("ended_at__isnull", True)), fields=("service",), name="uniq_active_svc_bill_session"),
        ),
        migrations.CreateModel(
            name="ServiceBillingTransaction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("user_id_snapshot", models.CharField(max_length=64)),
                ("service_id_snapshot", models.CharField(max_length=64)),
                ("amount", models.DecimalField(decimal_places=3, max_digits=14)),
                ("balance_before", models.DecimalField(decimal_places=3, max_digits=14)),
                ("balance_after", models.DecimalField(decimal_places=3, max_digits=14)),
                ("hourly_rate", models.DecimalField(decimal_places=3, max_digits=14)),
                ("usage_started_at", models.DateTimeField()),
                ("usage_ended_at", models.DateTimeField()),
                ("usage_seconds", models.DecimalField(decimal_places=6, max_digits=18)),
                ("idempotency_key", models.CharField(max_length=64, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("session", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="transactions", to="services.servicebillingsession")),
                ("service", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="billing_transactions", to="services.service")),
                ("user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="service_billing_transactions", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(fields=["user", "created_at"], name="svc_bill_txn_user_time_idx"),
                    models.Index(fields=["service_id_snapshot", "created_at"], name="svc_bill_txn_service_time_idx"),
                ],
            },
        ),
    ]
