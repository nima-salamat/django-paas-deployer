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

from .deployment import Deploy

class DeploymentEventOutbox(BaseModel):
    """Authoritative durable deployment event awaiting projection."""

    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    deployment = models.ForeignKey(
        "deploy.Deploy",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="event_outbox",
    )
    service_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    event_type = models.CharField(max_length=128)
    stage = models.CharField(max_length=64)
    level = models.CharField(max_length=16, default="info")
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    payload = models.JSONField(default=dict)
    dispatched_at = models.DateTimeField(null=True, blank=True, db_index=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")

    class Meta:
        ordering = ("occurred_at", "id")
        indexes = [
            models.Index(fields=("dispatched_at", "occurred_at")),
            models.Index(fields=("deployment", "occurred_at")),
        ]
class DeployLog(BaseModel):
    # Stable correlation key matching DeploymentEventOutbox.event_id. This
    # field was introduced by migration 0027 and is used by the outbox
    # projector for idempotent DeployLog writes.
    event_id = models.UUIDField(
        blank=True,
        null=True,
        unique=True,
        db_index=True,
    )
    # The event store lives in a separate database, so these identifiers must
    # not create cross-database foreign-key constraints.
    # Cross-database log records use scalar ids only; no reverse ORM relation
    # is exposed on lifecycle models because those queries would hit the wrong DB.
    # DeployLog is a projection stored in the separate deployment log DB.
    # Deleting the primary Deploy/Service must never trigger a cross-database
    # cascade query against the log database; retention owns log lifecycle.
    deploy = models.ForeignKey(
        Deploy,
        verbose_name=_("Deploy"),
        related_name="+",
        on_delete=models.DO_NOTHING,
        db_constraint=False,
    )
    service = models.ForeignKey(
        Service,
        verbose_name=_("Service"),
        related_name="+",
        on_delete=models.DO_NOTHING,
        db_constraint=False,
    )
    stage = models.CharField(_("Stage"), max_length=64)
    event_type = models.CharField(_("Event Type"), max_length=96, default="deployment.event")
    level = models.CharField(_("Level"), max_length=16, default="info")
    message = models.TextField(_("Message"))
    progress = models.PositiveSmallIntegerField(_("Progress"), blank=True, null=True)
    details = models.JSONField(_("Details"), blank=True, null=True)
    exception_type = models.CharField(_("Exception Type"), max_length=128, blank=True, default="")
    traceback = models.TextField(_("Traceback"), blank=True, default="")

    class Meta:
        verbose_name = _("Deploy Log")
        verbose_name_plural = _("Deploy Logs")
        ordering = ("created_at",)

    def __str__(self):
        return f"Deployment {self.deploy_id}: {self.stage} - {self.level}"
