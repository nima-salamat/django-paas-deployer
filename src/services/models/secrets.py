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


class ServiceSecret(BaseModel):
    """Versioned encrypted secret container owned by a Service."""
    service = models.ForeignKey("Service", related_name="secrets", on_delete=models.CASCADE)
    key = models.CharField(max_length=128)
    current_version = models.PositiveIntegerField(default=0)
    description = models.CharField(max_length=255, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ("key",)
        constraints = [
            models.UniqueConstraint(fields=("service", "key"), name="uniq_service_secret_key")
        ]

    def get_current_value(self) -> str:
        version = self.versions.filter(version=self.current_version).first()
        if version is None:
            return ""
        return version.get_value()
class ServiceSecretVersion(BaseModel):
    """Immutable version of a ServiceSecret payload."""
    secret = models.ForeignKey(ServiceSecret, related_name="versions", on_delete=models.CASCADE)
    version = models.PositiveIntegerField()
    ciphertext = models.TextField()
    created_by = models.ForeignKey(
        "users.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="service_secret_versions",
    )
    note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ("-version",)
        constraints = [
            models.UniqueConstraint(fields=("secret", "version"), name="uniq_service_secret_version")
        ]

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).values("secret_id", "version", "ciphertext").first()
            if old and (
                old["secret_id"] != self.secret_id
                or old["version"] != self.version
                or old["ciphertext"] != self.ciphertext
            ):
                raise ValidationError("ServiceSecretVersion is immutable after creation.")
        super().save(*args, **kwargs)

    def set_value(self, value: str):
        from services.secret_store import encrypt_secret
        self.ciphertext = encrypt_secret(str(value or ""))

    def get_value(self) -> str:
        from services.secret_store import decrypt_secret
        return decrypt_secret(self.ciphertext)
