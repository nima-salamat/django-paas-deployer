from django.db import connections, models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from core.global_settings.config import NameChoices, PlanTypeChoices, PLATFORM_CHOICES, StorageTypeChoices
from core.base.BaseModel import BaseModel


class Plan(BaseModel):
    name = models.CharField(
        _("Name"),
        max_length=50,
        choices=NameChoices.choices,
        default=NameChoices.BRONZE,
        help_text=_("Plan level name (e.g. Bronze, Silver, etc.)")
    )
    platform = models.CharField(
        _("Platform"),
        max_length=20,
        choices=PLATFORM_CHOICES,
        help_text=_("Technology platform this plan supports")
    )
    max_cpu = models.FloatField(_("Maximum CPU (vCPU)"))
    max_ram = models.FloatField(_("Maximum RAM (MB)"))
    max_storage = models.PositiveIntegerField(_("Maximum Storage (GB)"))
    price_per_hour = models.FloatField(
        _("Price Per Hour (Toman)"),
        default=0.0,
        help_text=_("Hourly pricing in Toman")
    )
    storage_type = models.CharField(
        _("Storage Type"),
        max_length=10,
        choices=StorageTypeChoices.choices,
        default=StorageTypeChoices.HDD
    )
    plan_type = models.CharField(
        _("Plan Type"),
        max_length=10,
        choices=PlanTypeChoices.choices,
        default= PlanTypeChoices.APP
    )
    # Runtime logging commercial limits (independent from max_storage app disk)
    log_retention_days = models.PositiveIntegerField(
        _("Log retention (days)"), null=True, blank=True,
        help_text=_("Null inherits platform default."),
    )
    log_storage_mb = models.PositiveIntegerField(
        _("Log storage quota (MB)"), null=True, blank=True,
        help_text=_("Per-service persistent log storage. Null inherits platform default."),
    )
    log_ingest_bytes_per_sec = models.PositiveIntegerField(
        _("Log ingest limit (bytes/sec)"), null=True, blank=True,
    )
    persistent_logging = models.BooleanField(
        _("Persistent logging"), null=True, blank=True,
        help_text=_("Null inherits platform default."),
    )
    realtime_logging = models.BooleanField(
        _("Realtime logging"), null=True, blank=True,
    )
    log_quota_behavior = models.CharField(
        _("Log quota behavior"), max_length=32, blank=True, default="",
        help_text=_("fifo_delete | drop_new | realtime_only; blank inherits platform."),
    )


    class Meta:
        verbose_name = _("Plan")
        verbose_name_plural = _("Plans")

    def __str__(self):
        return f"{self.name} - {self.platform}"

    def __repr__(self):
        return f"<Plan {self.name} ({self.platform})>"

    def save(self, *args, **kwargs):
        """Rebase not-yet-open billing sessions when this Plan's rate changes.

        Active sessions keep their snapshotted rate. Services without an active
        session receive a monotonic billing cursor so a newly paid Plan cannot
        charge runtime that predates the price change.
        """
        using = kwargs.get("using")
        atomic_kwargs = {"using": using} if using else {}
        with transaction.atomic(**atomic_kwargs):
            manager = type(self).objects.using(using) if using else type(self).objects
            lock_manager = (
                manager.select_for_update(no_key=True)
                if connections[using or "default"].features.has_select_for_update_no_key
                else manager
            )
            previous = (
                lock_manager.filter(pk=self.pk)
                .values("price_per_hour")
                .first()
                if self.pk else None
            )
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                update_fields = set(update_fields)
            updates_price = update_fields is None or "price_per_hour" in update_fields
            price_changed = (
                updates_price
                and previous is not None
                and previous["price_per_hour"] != self.price_per_hour
            )
            effective_at = timezone.now() if price_changed else None

            super().save(*args, **kwargs)

            if price_changed:
                from services.models import Service, ServiceBillingSession

                service_manager = Service.objects.using(using) if using else Service.objects
                session_manager = (
                    ServiceBillingSession.objects.using(using)
                    if using else ServiceBillingSession.objects
                )
                # Serialize with billing reconciliation and Service plan
                # reassignment. Billing locks Service rows before creating a
                # session; locking these rows first lets this transaction
                # re-check active sessions after any in-flight settlement.
                service_ids = list(
                    service_manager.select_for_update()
                    .filter(plan_id=self.pk)
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                if service_ids:
                    active_service_ids = session_manager.filter(
                        ended_at__isnull=True,
                        service_id__in=service_ids,
                    ).values("service_id")
                    service_manager.filter(
                        pk__in=service_ids,
                        plan_id=self.pk,
                    ).exclude(
                        pk__in=active_service_ids,
                    ).filter(
                        models.Q(billing_last_observed_at__isnull=True)
                        | models.Q(billing_last_observed_at__lt=effective_at)
                    ).update(billing_last_observed_at=effective_at)

    @property
    def price_per_day(self):
        return round(self.price_per_hour * 24, 2)

    @property
    def price_per_month(self):
        return round(self.price_per_hour * 24 * 30, 2)
