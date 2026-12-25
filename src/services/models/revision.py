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


def revision_artifact_path(instance, filename):
    service_id = getattr(instance, "service_id", None) or "unknown"
    revision = getattr(instance, "revision_number", None) or "pending"
    safe = str(filename).replace("\\", "/").split("/")[-1]
    return f"service-revisions/{service_id}/r{revision}/{safe}"
class ServiceRevision(BaseModel):
    """Immutable executable snapshot for a Service.

    A revision owns its deployable source artifact. ``source_deploy`` is kept
    only as historical provenance and must not be required to reproduce the
    revision.
    """

    class State(models.TextChoices):
        CREATED = "created", _("Created")
        ACTIVE = "active", _("Active")
        SUPERSEDED = "superseded", _("Superseded")
        FAILED = "failed", _("Failed")

    service = models.ForeignKey("Service", related_name="revisions", on_delete=models.CASCADE)
    revision_number = models.PositiveIntegerField()
    state = models.CharField(max_length=20, choices=State.choices, default=State.CREATED)
    source_deploy = models.ForeignKey(
        "deploy.Deploy", related_name="source_revisions",
        on_delete=models.SET_NULL, null=True, blank=True,
    )
    artifact_file = models.FileField(
        upload_to=revision_artifact_path,
        null=True,
        blank=True,
        help_text=_("Immutable source artifact captured for this revision."),
    )
    created_by = models.ForeignKey(
        User, related_name="service_revisions",
        on_delete=models.SET_NULL, null=True, blank=True,
    )
    config_snapshot = models.JSONField(default=dict)
    process_snapshot = models.JSONField(default=list)
    secret_keys = models.JSONField(default=list)
    secret_refs = models.JSONField(default=list, blank=True)
    source_snapshot = models.JSONField(default=dict, blank=True)
    build_snapshot = models.JSONField(default=dict, blank=True)
    runtime_snapshot = models.JSONField(default=dict, blank=True)
    environment_snapshot = models.JSONField(default=dict, blank=True)
    endpoint_snapshot = models.JSONField(default=list, blank=True)
    volume_snapshot = models.JSONField(default=list, blank=True)
    network_snapshot = models.JSONField(default=list, blank=True)
    graph_snapshot = models.JSONField(default=dict, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-revision_number",)
        constraints = [
            models.UniqueConstraint(fields=("service", "revision_number"), name="uniq_service_revision_number")
        ]

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).values(
                "config_snapshot", "process_snapshot", "secret_keys", "secret_refs",
                "source_snapshot", "build_snapshot", "runtime_snapshot",
                "environment_snapshot", "endpoint_snapshot", "volume_snapshot",
                "network_snapshot", "graph_snapshot", "artifact_file", "revision_number", "service_id",
            ).first()
            if old and any([
                old["config_snapshot"] != self.config_snapshot,
                old["process_snapshot"] != self.process_snapshot,
                old["secret_keys"] != self.secret_keys,
                old["secret_refs"] != self.secret_refs,
                old["source_snapshot"] != self.source_snapshot,
                old["build_snapshot"] != self.build_snapshot,
                old["runtime_snapshot"] != self.runtime_snapshot,
                old["environment_snapshot"] != self.environment_snapshot,
                old["endpoint_snapshot"] != self.endpoint_snapshot,
                old["volume_snapshot"] != self.volume_snapshot,
                old["network_snapshot"] != self.network_snapshot,
                old["graph_snapshot"] != self.graph_snapshot,
                old["artifact_file"] != self.artifact_file,
                old["revision_number"] != self.revision_number,
                old["service_id"] != self.service_id,
            ]):
                raise ValidationError("ServiceRevision is immutable after creation.")
        super().save(*args, **kwargs)
