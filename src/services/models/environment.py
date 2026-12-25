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


class ServiceEnvironmentVariable(BaseModel):
    """Non-secret or secret-backed environment variable owned by a Service."""
    class Scope(models.TextChoices):
        BUILD = "build", _("Build")
        RUNTIME = "runtime", _("Runtime")
        BOTH = "both", _("Build and runtime")

    service = models.ForeignKey("Service", related_name="environment_variables", on_delete=models.CASCADE)
    key = models.CharField(max_length=128)
    value = models.TextField(blank=True, default="")
    secret = models.ForeignKey(
        "ServiceSecret", related_name="environment_variables",
        on_delete=models.SET_NULL, null=True, blank=True,
    )
    scope = models.CharField(max_length=16, choices=Scope.choices, default=Scope.RUNTIME)
    enabled = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("key",)
        constraints = [
            models.UniqueConstraint(fields=("service", "key"), name="uniq_service_environment_key")
        ]

    def resolve_value(self) -> str:
        if self.secret_id:
            return self.secret.get_current_value()
        return str(self.value or "")
