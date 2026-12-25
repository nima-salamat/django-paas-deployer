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


class DatabaseResource(BaseModel):
    """Managed database resource represented independently from workload Services."""
    class Engine(models.TextChoices):
        MYSQL = "mysql", _("MySQL")
        MARIADB = "mariadb", _("MariaDB")
        POSTGRESQL = "postgresql", _("PostgreSQL")
        MONGODB = "mongodb", _("MongoDB")
        REDIS = "redis", _("Redis")
        ORACLE = "oracle", _("Oracle")

    owner = models.ForeignKey(User, related_name="database_resources", on_delete=models.CASCADE)
    provider_service = models.OneToOneField(
        "Service", related_name="database_resource", on_delete=models.SET_NULL,
        null=True, blank=True,
    )
    name = models.CharField(max_length=64)
    engine = models.CharField(max_length=32, choices=Engine.choices)
    host = models.CharField(max_length=255, blank=True, default="")
    port = models.PositiveIntegerField(null=True, blank=True)
    database_name = models.CharField(max_length=128, blank=True, default="")
    access_policy = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, default="provisioning")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("owner", "name"), name="uniq_database_resource_owner_name")
        ]
class DatabaseCredential(BaseModel):
    """Encrypted credential material owned by a DatabaseResource."""
    database = models.OneToOneField(
        DatabaseResource,
        related_name="credential",
        on_delete=models.CASCADE,
    )
    username = models.CharField(max_length=128, blank=True, default="")
    password_ciphertext = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField(default=1)

    def set_password(self, value: str) -> None:
        from services.secret_store import encrypt_secret
        self.password_ciphertext = encrypt_secret(str(value or ""))

    def get_password(self) -> str:
        if not self.password_ciphertext:
            return ""
        from services.secret_store import decrypt_secret
        return decrypt_secret(self.password_ciphertext)
class ServiceDatabaseBinding(BaseModel):
    """Connects a workload Service to a managed DatabaseResource."""
    service = models.ForeignKey("Service", related_name="database_bindings", on_delete=models.CASCADE)
    database = models.ForeignKey(DatabaseResource, related_name="bindings", on_delete=models.CASCADE)
    alias = models.CharField(max_length=64, default="default")
    env_prefix = models.CharField(max_length=32, default="DB")
    access_mode = models.CharField(max_length=16, default="rw")
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("service", "database", "alias"), name="uniq_service_database_binding")
        ]
