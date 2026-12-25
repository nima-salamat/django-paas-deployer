from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from core.base.BaseModel import BaseModel
from services.models import Service
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
import uuid
import hashlib
import json


def zip_file_path(instance, filename):
    user_id = getattr(getattr(instance.service, "user", None), "id", "unknown")
    return f"deployments/{user_id}/{instance.name}/{filename}"
class DeploymentStatusChoices(models.TextChoices):
    PENDING = "pending", _("Pending")
    RUNNING = "running", _("Running")
    SUCCEEDED = "succeeded", _("Succeeded")
    FAILED = "failed", _("Failed")
    ROLLING_BACK = "rolling_back", _("Rolling back")
    ROLLED_BACK = "rolled_back", _("Rolled back")
    CANCELLED = "cancelled", _("Cancelled")
class RollbackStatusChoices(models.TextChoices):
    NOT_REQUIRED = "not_required", _("Not required")
    PENDING = "pending", _("Pending")
    SUCCEEDED = "succeeded", _("Succeeded")
    FAILED = "failed", _("Failed")
class CleanupStatusChoices(models.TextChoices):
    NOT_REQUIRED = "not_required", _("Not required")
    PENDING = "pending", _("Pending")
    CLEAN = "clean", _("Clean")
    DEGRADED = "degraded", _("Degraded")
    CRITICAL = "critical", _("Critical")
class DeploymentResourceStateChoices(models.TextChoices):
    PLANNED = "planned", _("Planned")
    CREATED = "created", _("Created")
    STARTED = "started", _("Started")
    READY = "ready", _("Ready")
    ACTIVE = "active", _("Active")
    RETIRED = "retired", _("Retired")
    FAILED = "failed", _("Failed")
    CLEANUP_PENDING = "cleanup_pending", _("Cleanup pending")
class ReleaseStatusChoices(models.TextChoices):
    PREPARED = "prepared", _("Prepared")
    READY = "ready", _("Ready")
    PROMOTED = "promoted", _("Promoted")
    RETIRED = "retired", _("Retired")
    FAILED = "failed", _("Failed")
    ROLLED_BACK = "rolled_back", _("Rolled back")
class Deploy(BaseModel):
    name = models.CharField(verbose_name=_("Name"), max_length=50)
    service = models.ForeignKey(Service, verbose_name=_("Service"), on_delete=models.CASCADE)
    revision = models.ForeignKey(
        "services.ServiceRevision",
        verbose_name=_("Service Revision"),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deployments",
        help_text=_("Immutable service configuration snapshot executed by this deployment."),
    )
    created_by = models.ForeignKey(
        "users.User",
        verbose_name=_("Created by"),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_deploys",
        help_text=_("User who uploaded this deploy (for share permission scoping)."),
    )
    version = models.DecimalField(_("Version"), max_digits=5, decimal_places=2, default=0.00, help_text=_("Deployment version, e.g., 1.0"))
    release_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    # release_id remains the historical per-attempt UUID; release is the reusable immutable aggregate.
    release_reference = models.ForeignKey(
        "deploy.Release", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="deployment_attempts",
        help_text=_("Reusable immutable Release referenced by this execution attempt."),
    )
    artifact = models.ForeignKey(
        "deploy.BuildArtifact", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="deployment_attempts",
    )
    source_revision = models.CharField(max_length=255, blank=True, default="", db_index=True)
    image_ref = models.CharField(max_length=384, blank=True, default="")
    image_digest = models.CharField(max_length=255, blank=True, default="")
    runtime_revision_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    runtime_spec = models.JSONField(blank=True, null=True)
    runtime_spec_sha256 = models.CharField(max_length=64, blank=True, default="")
    cleanup_status = models.CharField(max_length=24, choices=CleanupStatusChoices.choices, default=CleanupStatusChoices.NOT_REQUIRED)
    cleanup_failures = models.JSONField(default=list, blank=True)
    reconciliation_required = models.BooleanField(default=False, db_index=True)
    zip_file = models.FileField(verbose_name=_("ZIP File"), upload_to=zip_file_path, blank=True, null=True)
    config = models.JSONField(verbose_name=_("Configuration"), blank=True, null=True)
    started_at = models.DateTimeField(verbose_name=_("Start Time"), blank=True, null=True, editable=False)
    completed_at = models.DateTimeField(verbose_name=_("Completion Time"), blank=True, null=True, editable=False)
    updated_file_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        _("Deployment Status"),
        max_length=32,
        choices=DeploymentStatusChoices.choices,
        default=DeploymentStatusChoices.PENDING,
    )
    stage = models.CharField(_("Deployment Stage"), max_length=64, blank=True, default="idle")
    base_image_wait_started_at = models.DateTimeField(
        _("Base Image Wait Started"), blank=True, null=True, editable=False,
        help_text=_("Start of this deployment's dedicated base-image build/wait phase."),
    )
    base_image_ready_at = models.DateTimeField(
        _("Base Image Ready"), blank=True, null=True, editable=False,
        help_text=_("Timestamp when all required base runtime images became available."),
    )
    application_started_at = models.DateTimeField(
        _("Application Phase Started"), blank=True, null=True, editable=False,
        help_text=_("Start of the normal application deployment budget after base images are ready."),
    )
    progress = models.PositiveSmallIntegerField(_("Deployment Progress"), default=0)
    status_message = models.TextField(_("Status Message"), blank=True, default="")
    error_message = models.TextField(_("Error Message"), blank=True, default="")
    rollback_status = models.CharField(
        _("Rollback Status"),
        max_length=32,
        choices=RollbackStatusChoices.choices,
        default=RollbackStatusChoices.NOT_REQUIRED,
    )
    health_status = models.CharField(_("Health Status"), max_length=64, blank=True, default="")
    container_status = models.CharField(_("Container Status"), max_length=64, blank=True, default="")
    image_status = models.CharField(_("Image Status"), max_length=64, blank=True, default="")
    volume_status = models.CharField(_("Volume Status"), max_length=64, blank=True, default="")
    network_status = models.CharField(_("Network Status"), max_length=64, blank=True, default="")
    cancel_requested = models.BooleanField(_("Cancel Requested"), default=False)
    execution_task_id = models.CharField(
        _("Execution Task ID"), max_length=64, blank=True, default="", db_index=True,
        help_text=_("Celery task currently owning this deployment execution."),
    )
    worker_heartbeat_at = models.DateTimeField(
        _("Worker Heartbeat"), blank=True, null=True, db_index=True,
        help_text=_("Last heartbeat from the worker that owns this deployment."),
    )
    expected_lifecycle_generation = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Lifecycle generation captured when this deployment intent was queued."),
    )
    expected_active_revision_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=_("Active revision observed when this deployment intent was queued."),
    )
    worker_recovery_attempts = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Bounded number of same-task recoveries after a lost Celery worker process."),
    )
    previous_deploy = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="replacement_deployments",
        help_text=_("Previously active deployment replaced by this deployment."),
    )
    operation = models.CharField(blank=True, db_index=True, default="", max_length=64)
    operation_started_at = models.DateTimeField(blank=True, null=True)
    operation_resource_id = models.CharField(blank=True, default="", max_length=255)
    operation_previous_resource_id = models.CharField(blank=True, default="", max_length=255)
    recovery_metadata = models.JSONField(blank=True, null=True)
    MAX_ZIP_SIZE_MB = 100
    # Set by admin API path to skip the zip size cap for staff/superuser uploads
    skip_zip_size_limit = False

    class Meta:
        verbose_name = _("Deploy")
        verbose_name_plural = _("Deploy")
        constraints = [
            models.UniqueConstraint(
                fields=("service", "name"),
                name="uniq_deploy_service_name",
            ),
        ]
    
    def clean(self):
        super().clean()
        if getattr(self, "skip_zip_size_limit", False):
            return
        if self.zip_file:
            try:
                size = self.zip_file.size
            except Exception:
                # Missing storage object / closed file — skip size check rather
                # than turn a later save() into an opaque 500.
                return
            if size is not None and size > self.MAX_ZIP_SIZE_MB * 1024 * 1024:
                raise ValidationError({
                    "zip_file": _(f"ZIP file size must be under {self.MAX_ZIP_SIZE_MB} MB.")
                })
    
    def save(self, *args, **kwargs):
        # Persist the immutable lifecycle intent before the Celery task is
        # published. Reading these values in the worker would let an old task
        # adopt a newer Start/Stop intent merely because it started later.
        if self._state.adding and self.service_id:
            service = self._state.fields_cache.get("service")
            if service is None:
                service = Service.objects.only(
                    "lifecycle_generation", "active_revision_id"
                ).filter(pk=self.service_id).first()
            if service is not None:
                if self.expected_lifecycle_generation is None:
                    self.expected_lifecycle_generation = int(
                        getattr(service, "lifecycle_generation", 0) or 0
                    )
                if not self.expected_active_revision_id:
                    self.expected_active_revision_id = str(
                        getattr(service, "active_revision_id", "") or ""
                    )

        skip = bool(kwargs.pop("skip_zip_size_limit", False) or getattr(self, "skip_zip_size_limit", False))
        if skip:
            self.skip_zip_size_limit = True

        # Only inspect zip_file when this save will persist that field. This
        # keeps partial update_fields saves from deleting an unrelated archive.
        update_fields = kwargs.get("update_fields")
        zip_field_will_save = update_fields is None or "zip_file" in update_fields

        old_zip_name = None
        old_zip_storage = None
        file_changed = False
        if self.pk and zip_field_will_save:
            try:
                old = Deploy.objects.only("zip_file").get(pk=self.pk)
                old_name = getattr(old.zip_file, "name", "") if old.zip_file else ""
                new_name = getattr(self.zip_file, "name", "") if self.zip_file else ""
                file_changed = old_name != new_name
                if file_changed and old_name:
                    old_zip_name = old_name
                    old_zip_storage = old.zip_file.storage
            except Deploy.DoesNotExist:
                file_changed = bool(self.zip_file)
        elif not self.pk and zip_field_will_save:
            file_changed = bool(self.zip_file)

        if file_changed:
            self.updated_file_at = timezone.now()
            if update_fields is not None:
                update_fields = set(update_fields)
                update_fields.update({"zip_file", "updated_file_at"})
                kwargs["update_fields"] = update_fields

        self.full_clean()
        super().save(*args, **kwargs)

        # Django FileField does not remove the previous storage object when a
        # new archive replaces it. Delete it only after the new save succeeds.
        if old_zip_name and old_zip_storage:
            try:
                if old_zip_storage.exists(old_zip_name):
                    old_zip_storage.delete(old_zip_name)
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "Failed to remove replaced ZIP for Deploy %s: %s",
                    self.pk,
                    old_zip_name,
                )
    
    def lifecycle_phase_started_at(self):
        """Return the authoritative timestamp for the current lifecycle phase."""
        stage = str(self.stage or "").strip().lower()
        if stage == "base_image":
            return self.base_image_wait_started_at or self.started_at
        return self.application_started_at or self.started_at

    def lifecycle_phase_deadline(
        self,
        *,
        base_timeout_minutes: int,
        application_timeout_minutes: int,
        now=None,
    ):
        """Return the current phase deadline without mixing base/app budgets."""
        now = now or timezone.now()
        started = self.lifecycle_phase_started_at()
        if not started:
            return None
        stage = str(self.stage or "").strip().lower()
        timeout_minutes = (
            base_timeout_minutes
            if stage == "base_image"
            else application_timeout_minutes
        )
        from datetime import timedelta
        return started + timedelta(minutes=max(0, int(timeout_minutes)))

    def __str__(self):
        return f"{self.name} (v{self.version})"
class DeploymentResource(BaseModel):
    """Durable resource ownership journal for deployment lifecycle recovery."""

    deployment = models.ForeignKey("deploy.Deploy", on_delete=models.CASCADE, related_name="resources")
    kind = models.CharField(max_length=64)
    name = models.CharField(max_length=255)
    runtime_id = models.CharField(max_length=255, blank=True, default="")
    state = models.CharField(max_length=32, choices=DeploymentResourceStateChoices.choices, default=DeploymentResourceStateChoices.PLANNED)
    owned = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True, default="")
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("deployment", "kind", "name"), name="uniq_deployment_resource"),
        ]
        indexes = [
            models.Index(fields=("deployment", "state")),
            models.Index(fields=("kind", "name")),
        ]
