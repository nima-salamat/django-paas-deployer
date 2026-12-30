from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0007_user_language"),
    ]

    operations = [
        migrations.CreateModel(
            name="AccountBalanceAdjustment",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("delta", models.DecimalField(decimal_places=3, max_digits=14)),
                ("balance_before", models.DecimalField(decimal_places=3, max_digits=14)),
                ("balance_after", models.DecimalField(decimal_places=3, max_digits=14)),
                ("reason", models.CharField(max_length=500)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="balance_adjustments_performed", to=settings.AUTH_USER_MODEL)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="balance_adjustments", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(fields=["user", "created_at"], name="user_balance_adj_time_idx"),
                ],
            },
        ),
    ]
