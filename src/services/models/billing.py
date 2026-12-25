from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db.models import Sum, Q
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
from plans.models import Plan
from users.models import User
from core.base.BaseModel import BaseModel
from django.conf import settings

from core.global_settings.config import SERVICE_STATUS_CHOICES, VOLUME_MODE_CHOICES
from deployments.common.docker_identity import (
    canonical_network_name,
    canonical_service_name,
    canonical_volume_name,
)


class ServiceBillingSession(models.Model):
    """One continuous billable runtime interval for a service group.

    hourly_rate is snapshotted at session start. unbilled_amount carries
    sub-milli-Toman fractions so frequent polling does not introduce rounding
    drift. There can be only one open session per Service.
    """
    service = models.ForeignKey("Service", related_name="billing_sessions", on_delete=models.CASCADE)
    started_at = models.DateTimeField()
    last_billed_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    hourly_rate = models.DecimalField(max_digits=14, decimal_places=3)
    unbilled_amount = models.DecimalField(max_digits=24, decimal_places=12, default=0)
    total_charged = models.DecimalField(max_digits=14, decimal_places=3, default=0)
    stop_requested_at = models.DateTimeField(null=True, blank=True)
    stop_task_id = models.CharField(max_length=64, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-started_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("service",),
                condition=Q(ended_at__isnull=True),
                name="uniq_active_svc_bill_session",
            ),
        ]
        indexes = [
            models.Index(fields=("ended_at", "last_billed_at"), name="svc_bill_sess_state_idx"),
        ]

    def __str__(self):
        return f"Billing session for {self.service_id} at {self.started_at.isoformat()}"
class ServiceBillingTransaction(models.Model):
    """Immutable credit debit ledger row for one metering interval."""
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="service_billing_transactions",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    user_id_snapshot = models.CharField(max_length=64)
    service = models.ForeignKey(
        "Service",
        related_name="billing_transactions",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    service_id_snapshot = models.CharField(max_length=64)
    session = models.ForeignKey(
        ServiceBillingSession,
        related_name="transactions",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    amount = models.DecimalField(max_digits=14, decimal_places=3)
    balance_before = models.DecimalField(max_digits=14, decimal_places=3)
    balance_after = models.DecimalField(max_digits=14, decimal_places=3)
    hourly_rate = models.DecimalField(max_digits=14, decimal_places=3)
    usage_started_at = models.DateTimeField()
    usage_ended_at = models.DateTimeField()
    usage_seconds = models.DecimalField(max_digits=18, decimal_places=6)
    idempotency_key = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("user", "created_at"), name="svc_bill_txn_user_time_idx"),
            models.Index(fields=("service_id_snapshot", "created_at"), name="svc_bill_txn_service_time_idx"),
        ]

    def __str__(self):
        return f"Service charge {self.amount} for {self.service_id_snapshot}"
class ServiceBillingConfig(models.Model):
    """Singleton containing the immutable billing cut-over timestamp."""

    key = models.CharField(
        max_length=16,
        primary_key=True,
        default="default",
        editable=False,
    )
    enabled_at = models.DateTimeField()

    def __str__(self):
        return f"Service billing enabled at {self.enabled_at.isoformat()}"
