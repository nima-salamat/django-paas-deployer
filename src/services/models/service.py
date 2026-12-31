from django.db import models, transaction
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


class Service(BaseModel):
    name = models.CharField(_("Name"), max_length=30, unique=True)
    user = models.ForeignKey(
        User,
        verbose_name=_("User"),
        on_delete=models.CASCADE,
    )
    plan = models.ForeignKey(
        Plan,
        verbose_name=_("Plan"),
        on_delete=models.CASCADE,
    )
    network = models.ForeignKey(
        "PrivateNetwork",
        verbose_name=_("Private Network"),
        on_delete=models.RESTRICT,
        null=True,
        related_name="Service",
    )

    # Keep the model default aligned with the persisted migration contract.
    # Development callers that need a writable root filesystem should opt in
    # explicitly rather than making schema state depend on DEBUG.
    read_only = models.BooleanField(_("Read only"), default=True)

    selected_deploy = models.OneToOneField(
        "deploy.Deploy",
        verbose_name=_("Selected Deploy"),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    candidate_deploy = models.ForeignKey(
        "deploy.Deploy",
        verbose_name=_("Candidate Deploy"),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="candidate_for_services",
        help_text=_("User-selected deployment candidate. This is not the active runtime release."),
    )
    selected_deploy_at = models.DateTimeField(blank=True, null=True)
    active_revision = models.ForeignKey(
        "ServiceRevision",
        verbose_name=_("Active Revision"),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="active_for_services",
    )
    deploy_started = models.DateTimeField(blank=True, null=True)
    deployed_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        _("Deploy Status"),
        choices=SERVICE_STATUS_CHOICES.choices,
        default=SERVICE_STATUS_CHOICES.STOPPED,
    )

    task_id = models.CharField(_("Task ID"), max_length=64, unique=True, null=True, blank=True)

    class SourceKind(models.TextChoices):
        ARCHIVE = "archive", _("Archive")
        GIT = "git", _("Git")
        DOCKERFILE = "dockerfile", _("Dockerfile")
        IMAGE = "image", _("Existing image")
        COMPOSE = "compose", _("Compose")
        CATALOG = "catalog", _("Catalog")
        GENERATED = "generated", _("Generated")

    source_kind = models.CharField(
        _("Source Kind"), max_length=20, choices=SourceKind.choices,
        default=SourceKind.ARCHIVE,
    )
    source_config = models.JSONField(
        _("Source Configuration"), default=dict, blank=True,
        help_text=_("Normalized source metadata. No runtime Docker state belongs here."),
    )
    build_config = models.JSONField(
        _("Build Configuration"), default=dict, blank=True,
    )
    runtime_config = models.JSONField(
        _("Runtime Configuration"), default=dict, blank=True,
    )
    desired_state = models.CharField(
        _("Desired State"), max_length=16,
        choices=(("stopped", _("Stopped")), ("running", _("Running")), ("deleted", _("Deleted"))),
        default="stopped",
    )
    lifecycle_generation = models.PositiveIntegerField(
        _("Lifecycle Generation"),
        default=0,
        help_text=(
            "Monotonic fence for desired_state. Incremented on every lifecycle "
            "intent (deploy/stop/delete). Stale workers must not overwrite a newer intent."
        ),
    )

    billing_last_observed_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="Latest billing observation or effective plan-assignment boundary; prevents retroactive runtime charges.",
    )
    def clean(self):
        super().clean()
        if self.pk:
            old = (
                type(self).objects
                .filter(pk=self.pk)
                .values("plan_id", "status", "network_id", "source_kind", "source_config")
                .first()
            )
            if old and old["source_kind"] == self.SourceKind.CATALOG:
                if old["plan_id"] != self.plan_id or old["network_id"] != self.network_id or old["source_kind"] != self.source_kind:
                    raise ValidationError("Catalog-managed Service execution ownership cannot be changed independently of its application.")
                old_source = dict(old["source_config"] or {})
                new_source = dict(self.source_config or {})
                if old_source != new_source:
                    raise ValidationError("Catalog-managed Service provenance is immutable.")
            transitional = {"queued", "deploying", "stopping"}
            if old and old["plan_id"] != self.plan_id and str(old["status"] or "").lower() in transitional:
                raise ValidationError(
                    {
                        "plan": (
                            "Plan changes are unavailable while the service is "
                            "transitioning. Stop the active operation first."
                        )
                    }
                )

    def save(self, *args, **kwargs):
        self.full_clean()

        using = kwargs.get("using")
        atomic_kwargs = {"using": using} if using else {}
        with transaction.atomic(**atomic_kwargs):
            manager = type(self).objects.using(using) if using else type(self).objects
            old = (
                manager.select_for_update()
                .filter(pk=self.pk)
                .values("plan_id", "selected_deploy_id", "billing_last_observed_at")
                .first()
                if self.pk else None
            )

            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                update_fields = set(update_fields)
            saves_selected_deploy = (
                update_fields is None
                or bool({"selected_deploy", "selected_deploy_id"} & update_fields)
            )
            saves_plan = (
                update_fields is None
                or bool({"plan", "plan_id"} & update_fields)
            )
            selected_deploy_changed = (
                saves_selected_deploy
                and (
                    old["selected_deploy_id"] != self.selected_deploy_id
                    if old else bool(self.selected_deploy)
                )
            )
            plan_changed = (
                saves_plan
                and old is not None
                and old["plan_id"] != self.plan_id
            )

            if selected_deploy_changed:
                self.selected_deploy_at = timezone.now()
                if update_fields is not None:
                    update_fields = set(update_fields)
                    update_fields.add("selected_deploy_at")

            if plan_changed:
                from .billing import ServiceBillingSession

                session_manager = (
                    ServiceBillingSession.objects.using(using)
                    if using else ServiceBillingSession.objects
                )
                has_open_session = session_manager.filter(
                    service_id=self.pk,
                    ended_at__isnull=True,
                ).exists()
                if not has_open_session:
                    effective_at = timezone.now()
                    previous_cursor = old["billing_last_observed_at"]
                    if previous_cursor is None or previous_cursor < effective_at:
                        self.billing_last_observed_at = effective_at
                        if update_fields is not None:
                            update_fields = set(update_fields)
                            update_fields.add("billing_last_observed_at")

            if update_fields is not None:
                kwargs["update_fields"] = update_fields
            super().save(*args, **kwargs)

    def get_docker_service_name(self):
        return canonical_service_name(self.id, self.name)

    @property
    def get_service_name(self):
        return self.get_docker_service_name()

    # ------------------------------------------------------------------
    # Storage quota helpers (plan.max_storage is GB → MB)
    # ------------------------------------------------------------------

    def get_storage_quota_mb(self) -> int:
        """Plan max_storage is in GB. Convert to MiB (1024-based)."""
        plan = None
        try:
            plan = self.plan
        except Exception:
            plan = None
        if plan is None:
            try:
                plan_id = getattr(self, "plan_id", None)
                if plan_id:
                    from plans.models import Plan
                    plan = Plan.objects.filter(pk=plan_id).only("max_storage").first()
            except Exception:
                plan = None
        try:
            gb = float(getattr(plan, "max_storage", 0) or 0) if plan is not None else 0.0
        except (TypeError, ValueError):
            gb = 0.0
        return max(0, int(gb * 1024))

    def get_used_storage_mb(self, *, exclude_volume_id=None) -> int:
        """
        Sum of size_mb of EVERY volume owned by this service.

        CRITICAL quota rule (same as Railway / Render persistent disks):
          - Ownership is Volume.service_id == this.id.
          - Soft-detached volumes (service_attachments cleared, FK kept)
            STILL count toward the plan limit.
          - Only hard-release (service=None) or permanent delete frees quota.
          - Attach vs detach does NOT change the sum — both are included.
          - Also includes any legacy row that still lists this service in
            service_attachments.
        """
        from django.db.models import Q
        from .storage import Volume

        sid = str(self.pk)
        qs = Volume.objects.filter(
            Q(service_id=self.pk) | Q(service_attachments__has_key=sid)
        ).distinct()
        if exclude_volume_id:
            qs = qs.exclude(pk=exclude_volume_id)
        total = qs.aggregate(s=Sum("size_mb"))["s"]
        return int(total or 0)

    def get_remaining_storage_mb(self, *, exclude_volume_id=None) -> int:
        quota = self.get_storage_quota_mb()
        used = self.get_used_storage_mb(exclude_volume_id=exclude_volume_id)
        return max(0, quota - used)

    def get_actual_storage_usage(self) -> dict:
        """Aggregate periodic storage snapshots without making Docker API calls."""
        from django.db.models import Q
        from datetime import timedelta
        from .storage import Volume
        rows = Volume.objects.filter(
            Q(service_id=self.pk) | Q(service_attachments__has_key=str(self.pk))
        ).distinct()
        measured_bytes = 0
        unknown_volumes = []
        count = 0
        measured_at = None
        now = timezone.now()
        for volume in rows:
            count += 1
            fresh = (
                volume.storage_usage_state == "fresh"
                and volume.storage_usage_measured_at is not None
                and volume.storage_usage_measured_at >= now - timedelta(minutes=15)
            )
            if not fresh or volume.storage_usage_bytes is None:
                unknown_volumes.append(str(volume.pk))
            else:
                measured_bytes += int(volume.storage_usage_bytes)
                if measured_at is None or volume.storage_usage_measured_at > measured_at:
                    measured_at = volume.storage_usage_measured_at
        return {
            "measured_used_bytes": measured_bytes if not unknown_volumes else None,
            "measured_used_mb": round(measured_bytes / (1024 * 1024), 2) if not unknown_volumes else None,
            "measured_usage_available": not unknown_volumes,
            "measured_volume_count": count,
            "unmeasured_volume_ids": unknown_volumes,
            "measured_at": measured_at.isoformat() if measured_at else None,
            "usage_state": "fresh" if not unknown_volumes else "stale_or_unknown",
        }

    def storage_quota_summary(self) -> dict:
        quota = self.get_storage_quota_mb()
        used = self.get_used_storage_mb()
        remaining = max(0, quota - used)
        actual = self.get_actual_storage_usage()
        return {
            "quota_mb": quota,
            "used_mb": used,
            "remaining_mb": remaining,
            # This summary reports allocated plan capacity, not bytes written.
            "quota_mode": "LOGICAL_ONLY",
            "enforcement_mode": "MONITORED_ONLY",
            "physical_enforcement": False,
            "limitation": "Docker local volumes report usage but do not enforce the declared per-volume capacity.",
            **actual,
            "quota_gb": round(quota / 1024, 2) if quota else 0,
            "used_gb": round(used / 1024, 2) if used else 0,
            "remaining_gb": round(remaining / 1024, 2) if remaining else 0,
        }

    def can_allocate_storage(self, size_mb: int, *, exclude_volume_id=None) -> tuple[bool, str]:
        """Return (ok, error_message)."""
        try:
            size = int(size_mb)
        except (TypeError, ValueError):
            return False, "Volume size must be a positive integer (MB)."
        if size <= 0:
            return False, "Volume size must be greater than zero."
        remaining = self.get_remaining_storage_mb(exclude_volume_id=exclude_volume_id)
        if size > remaining:
            return (
                False,
                (
                    f"Not enough storage on this service plan. "
                    f"Requested {size} MB, remaining {remaining} MB "
                    f"(plan limit {self.get_storage_quota_mb()} MB)."
                ),
            )
        return True, ""

    def __str__(self):
        return f"Service: {self.name}"
MAX_SERVICE_PROCESS_REPLICAS = 8
class ServiceProcess(BaseModel):
    """Mutable desired process definition owned by a Service."""
    service = models.ForeignKey(Service, related_name="processes", on_delete=models.CASCADE)
    name = models.CharField(max_length=64)
    process_type = models.CharField(max_length=32, default="custom")
    command = models.TextField(blank=True, null=True)
    entrypoint = models.TextField(blank=True, null=True)
    replicas = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(MAX_SERVICE_PROCESS_REPLICAS)])
    enabled = models.BooleanField(default=True)
    environment = models.JSONField(default=dict, blank=True)
    healthcheck = models.JSONField(default=dict, blank=True)
    resources = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("created_at", "name")
        constraints = [
            models.UniqueConstraint(fields=("service", "name"), name="uniq_service_process_name")
        ]

    def to_snapshot(self):
        return {
            "name": self.name,
            "process_type": self.process_type,
            "command": self.command,
            "entrypoint": self.entrypoint,
            "replicas": self.replicas,
            "enabled": self.enabled,
            "environment": dict(self.environment or {}),
            "healthcheck": dict(self.healthcheck or {}),
            "resources": dict(self.resources or {}),
            "metadata": dict(self.metadata or {}),
        }
