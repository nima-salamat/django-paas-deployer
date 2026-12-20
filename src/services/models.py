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


class PrivateNetwork(BaseModel):
    name = models.CharField(_("Name"), max_length=50)
    user = models.ForeignKey(User, verbose_name=_("User Network"), on_delete=models.CASCADE)
    description = models.TextField(_("Description"), blank=True)

    class Meta:
        verbose_name = _("Private Network")
        verbose_name_plural = _("Private Networks")

    def __str__(self):
        return self.name

    def get_docker_network_name(self):
        return canonical_network_name(self.id, self.name)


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
        PrivateNetwork,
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
        help_text="Latest successful Swarm runtime snapshot applied to prepaid billing.",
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

        selected_deploy_changed = False

        if self.pk and Service.objects.filter(pk=self.pk).exists():
            old = Service.objects.get(pk=self.pk)
            if old.selected_deploy != self.selected_deploy:
                selected_deploy_changed = True
        else:
            selected_deploy_changed = bool(self.selected_deploy)

        if selected_deploy_changed:
            self.selected_deploy_at = timezone.now()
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

    service = models.ForeignKey(Service, related_name="revisions", on_delete=models.CASCADE)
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




class ServiceEnvironmentVariable(BaseModel):
    """Non-secret or secret-backed environment variable owned by a Service."""
    class Scope(models.TextChoices):
        BUILD = "build", _("Build")
        RUNTIME = "runtime", _("Runtime")
        BOTH = "both", _("Build and runtime")

    service = models.ForeignKey(Service, related_name="environment_variables", on_delete=models.CASCADE)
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


class ServiceSecret(BaseModel):
    """Versioned encrypted secret container owned by a Service."""
    service = models.ForeignKey(Service, related_name="secrets", on_delete=models.CASCADE)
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


class ServiceEndpoint(BaseModel):
    """Desired endpoint declaration independent from Docker port publication."""
    class Exposure(models.TextChoices):
        PUBLIC = "public", _("Public")
        INTERNAL = "internal", _("Internal")

    class Protocol(models.TextChoices):
        HTTP = "http", _("HTTP")
        HTTPS = "https", _("HTTPS")
        TCP = "tcp", _("TCP")
        UDP = "udp", _("UDP")
        WS = "ws", _("WebSocket")

    service = models.ForeignKey(Service, related_name="endpoints", on_delete=models.CASCADE)
    process = models.ForeignKey(
        "ServiceProcess", related_name="endpoints",
        on_delete=models.SET_NULL, null=True, blank=True,
    )
    name = models.CharField(max_length=64)
    target_port = models.PositiveIntegerField()
    published_port = models.PositiveIntegerField(null=True, blank=True)
    protocol = models.CharField(max_length=16, choices=Protocol.choices, default=Protocol.HTTP)
    exposure = models.CharField(max_length=16, choices=Exposure.choices, default=Exposure.PUBLIC)
    hostname = models.CharField(max_length=255, blank=True, default="")
    path = models.CharField(max_length=255, blank=True, default="")
    tls = models.BooleanField(default=False)
    enabled = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(fields=("service", "name"), name="uniq_service_endpoint_name")
        ]

    def clean(self):
        super().clean()
        protocol = str(self.protocol or "").lower()
        exposure = str(self.exposure or "").lower()
        if not 1 <= int(self.target_port or 0) <= 65535:
            raise ValidationError({"target_port": "Target port must be between 1 and 65535."})
        if self.published_port is not None and not 1 <= int(self.published_port) <= 65535:
            raise ValidationError({"published_port": "Published port must be between 1 and 65535."})
        if exposure == self.Exposure.PUBLIC and protocol in {"tcp", "udp"} and self.published_port is None:
            raise ValidationError(
                {"published_port": "Public TCP/UDP endpoints require an explicit published host port."}
            )
        if protocol in {"tcp", "udp"} and self.path:
            raise ValidationError({"path": "TCP/UDP endpoints cannot define an HTTP path."})
        if protocol in {"tcp", "udp"} and self.tls:
            raise ValidationError({"tls": "TLS is only supported by HTTP-family endpoints."})

    @property
    def is_host_published(self) -> bool:
        return self.published_port is not None


class ServicePortReservation(BaseModel):
    """Exclusive reservation for a published host TCP/UDP port."""

    class State(models.TextChoices):
        ACTIVE = "active", _("Active")
        RELEASED = "released", _("Released")

    service = models.ForeignKey(
        Service, related_name="port_reservations",
        on_delete=models.CASCADE,
    )
    endpoint = models.OneToOneField(
        ServiceEndpoint, related_name="port_reservation",
        on_delete=models.CASCADE,
    )
    host_port = models.PositiveIntegerField()
    protocol = models.CharField(max_length=8, default="tcp")
    state = models.CharField(max_length=16, choices=State.choices, default=State.ACTIVE)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("host_port", "protocol"),
                condition=models.Q(state="active"),
                name="uniq_active_host_port_protocol",
            ),
        ]
        indexes = [
            models.Index(fields=("host_port", "protocol", "state")),
        ]


class ServiceNetworkAttachment(BaseModel):
    """Many-to-many network attachment with an optional service alias."""
    service = models.ForeignKey(Service, related_name="network_attachments", on_delete=models.CASCADE)
    network = models.ForeignKey(PrivateNetwork, related_name="service_attachments", on_delete=models.CASCADE)
    alias = models.CharField(max_length=128, blank=True, default="")
    internal = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("service", "network"), name="uniq_service_network_attachment")
        ]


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
        Service, related_name="database_resource", on_delete=models.SET_NULL,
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
    service = models.ForeignKey(Service, related_name="database_bindings", on_delete=models.CASCADE)
    database = models.ForeignKey(DatabaseResource, related_name="bindings", on_delete=models.CASCADE)
    alias = models.CharField(max_length=64, default="default")
    env_prefix = models.CharField(max_length=32, default="DB")
    access_mode = models.CharField(max_length=16, default="rw")
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("service", "database", "alias"), name="uniq_service_database_binding")
        ]

class Volume(BaseModel):
    """
    Docker volume owned by at most ONE service (exclusive).

    - Volumes do NOT share between services.
    - A service may have multiple volumes.
    - Total size_mb of volumes for a service must not exceed plan.max_storage (GB → MB).
    - service_attachments keeps bind/mode for the owning service only
      (single key = str(service.id)).
    """

    name = models.CharField(unique=True, max_length=32)
    user = models.ForeignKey(
        User,
        verbose_name=_("User"),
        on_delete=models.CASCADE,
    )
    # Exclusive ownership — one service only (null = unused / orphan)
    service = models.ForeignKey(
        Service,
        verbose_name=_("Service"),
        related_name="volumes",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text=_("Owning service. Volumes cannot be shared across services."),
    )
    # bind/mode for the owning service only: { "<service_id>": {"bind": "...", "mode": "rw"} }
    service_attachments = models.JSONField(
        _("Service Attachments"),
        default=dict,
        blank=True,
        help_text=_("Owning service ID → {bind, mode}. Only one service is allowed."),
    )
    default_bind = models.CharField(
        _("Default Bind Directory"), max_length=255, blank=True, default=""
    )
    default_mode = models.CharField(
        _("Default Mode"),
        max_length=255,
        choices=VOLUME_MODE_CHOICES.choices,
        default=VOLUME_MODE_CHOICES.READ_WRITE,
        blank=True,
    )
    size_mb = models.PositiveIntegerField()
    requested_enforcement_mode = models.CharField(
        _("Requested Storage Enforcement"),
        max_length=20,
        choices=(("MONITORED_ONLY", _("Monitor usage only")), ("HARD_ENFORCED", _("Enforce a hard quota"))),
        default="MONITORED_ONLY",
        help_text=_("Hard enforcement is rejected unless the configured storage backend can guarantee it."),
    )
    released_at = models.DateTimeField(
        _("Released At"),
        null=True,
        blank=True,
        db_index=True,
        help_text=_("When logical Service ownership was released while the Docker volume remained physically retained."),
    )
    reclaim_attempted_at = models.DateTimeField(
        _("Reclaim Attempted At"), null=True, blank=True, editable=False,
    )
    reclaim_error = models.TextField(
        _("Reclaim Error"), blank=True, default="", editable=False,
    )
    storage_usage_bytes = models.BigIntegerField(null=True, blank=True, editable=False)
    storage_usage_state = models.CharField(max_length=24, default="unknown", editable=False)
    storage_usage_measured_at = models.DateTimeField(null=True, blank=True, editable=False)
    storage_usage_error = models.TextField(blank=True, default="", editable=False)
    storage_runtime_state = models.CharField(max_length=24, default="unknown", editable=False)
    storage_driver = models.CharField(max_length=64, default="unknown", editable=False)
    storage_scope = models.CharField(max_length=32, default="unknown", editable=False)
    storage_attachments = models.JSONField(default=list, blank=True, editable=False)
    storage_deletion_blockers = models.JSONField(default=list, blank=True, editable=False)

    class Meta:
        verbose_name = _("Volume")
        verbose_name_plural = _("Volumes")

    def clean(self):
        super().clean()
        if self.requested_enforcement_mode == "HARD_ENFORCED":
            from deployments.core.volume_storage import validate_enforcement_request
            try:
                validate_enforcement_request("local", self.requested_enforcement_mode)
            except ValueError as exc:
                raise ValidationError({"requested_enforcement_mode": str(exc)}) from exc
        attachments = self.service_attachments or {}
        if self.pk:
            previous = (
                Volume.objects.filter(pk=self.pk)
                .values("size_mb", "service_id")
                .first()
            )
            if previous is not None:
                previous_service_id = previous.get("service_id")
                current_service_id = str(self.service_id) if self.service_id else None
                if previous_service_id and current_service_id and str(previous_service_id) != current_service_id:
                    raise ValidationError({
                        "service": (
                            "A provisioned volume cannot be reassigned directly to another "
                            "service. Release it first, then attach it to the new service."
                        )
                    })
            if previous is not None and int(previous["size_mb"]) != int(self.size_mb):
                # Logical resize is only allowed before the backing Docker volume
                # exists. Once provisioned, this installation has no verified
                # backend resize operation, so a DB-only size change would create
                # a false capacity claim.
                try:
                    from deployments.core.manager.volume_manager import Volume as DockerVolume
                    import docker.errors
                    docker_name = self.get_docker_volume_name()
                    try:
                        raw_volume = DockerVolume(docker_name).client.volumes.get(docker_name)
                    except docker.errors.NotFound:
                        raw_volume = None
                    if raw_volume is not None:
                        attrs = getattr(raw_volume, "attrs", {}) or {}
                        driver = str(attrs.get("Driver") or "local")
                        scope = str(attrs.get("Scope") or "").strip().lower() or None
                        from deployments.core.volume_storage import storage_capabilities
                        capabilities = storage_capabilities(driver, scope)
                        if not capabilities.supports_resize:
                            raise ValidationError({
                                "size_mb": (
                                    "Volume size cannot be changed after the backing Docker "
                                    "volume has been provisioned because the configured storage "
                                    "backend does not support verified online resize."
                                )
                            })
                except ValidationError:
                    raise
                except Exception as exc:
                    raise ValidationError({
                        "size_mb": (
                            "Cannot safely change volume size while the backing Docker "
                            "volume state cannot be verified."
                        )
                    }) from exc

        if self.service_id:
            sid = str(self.service_id)
            if attachments:
                if sid in attachments:
                    self.service_attachments = {sid: attachments[sid]}
                else:
                    self.service_attachments = {}
            # The caller that persists a volume holds the service-row lock.
            # Keeping the logical quota check here makes this the central
            # invariant used by create/attach/resize paths.
            ok, msg = self.service.can_allocate_storage(
                self.size_mb, exclude_volume_id=self.pk
            )
            if not ok:
                raise ValidationError({"size_mb": msg})
        else:
            if attachments:
                self.service_attachments = {}

    def save(self, *args, **kwargs):
        # Serialize both dimensions of storage mutation:
        #   1) the Volume row, so concurrent attach/reassign/resize writes
        #      cannot validate against the same stale state;
        #   2) the owning Service row, so logical quota allocation is a
        #      read/modify/write critical section.
        from django.db import transaction
        with transaction.atomic():
            previous_service_id = None
            if self.pk:
                previous = (
                    Volume.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values("service_id")
                    .first()
                )
                previous_service_id = previous.get("service_id") if previous else None

            # A service ownership transition to NULL is a logical RELEASE.
            # Record retained-storage state centrally so API/Wagtail/model
            # callers cannot free quota without leaving the physical state visible.
            release_transition = bool(previous_service_id and self.service_id is None)
            if release_transition and self.released_at is None:
                self.released_at = timezone.now()
                self.reclaim_attempted_at = None
                self.reclaim_error = ""

            if self.service_id:
                from .models import Service
                locked_service = Service.objects.select_for_update().get(pk=self.service_id)
                self.service = locked_service
                if self.released_at is not None:
                    self.released_at = None
                    self.reclaim_attempted_at = None
                    self.reclaim_error = ""

            update_fields = kwargs.get("update_fields")
            if release_transition or (self.service_id and self.released_at is None):
                if update_fields is not None:
                    update_fields = set(update_fields)
                    update_fields.update({
                        "released_at", "reclaim_attempted_at", "reclaim_error",
                    })
                    kwargs["update_fields"] = update_fields

            self.full_clean()
            self._normalize_service_attachments()
            return super().save(*args, **kwargs)

    def _normalize_service_attachments(self):
        if self.service_id:
            sid = str(self.service_id)
            att = dict(self.service_attachments or {})
            if att and sid in att:
                self.service_attachments = {sid: att[sid]}
            else:
                self.service_attachments = {}
        else:
            self.service_attachments = {}

    def attach_to_service(self, service: Service, bind: str = None, mode: str = None):
        """
        Attach (or re-attach) exclusively to one service.
        Raises ValidationError if quota exceeded or ownership conflict.
        """
        if str(service.user_id) != str(self.user_id):
            raise ValidationError(_("Volume and service must belong to the same user."))

        # Already owned by a different service?
        if self.service_id and str(self.service_id) != str(service.id):
            raise ValidationError(
                _(
                    "This volume is already attached to another service. "
                    "Volumes cannot be shared between services."
                )
            )

        # Quota
        ok, msg = service.can_allocate_storage(
            self.size_mb, exclude_volume_id=self.pk
        )
        if not ok:
            raise ValidationError(msg)

        if bind is None:
            bind = self.default_bind or "/data"
        if mode is None:
            mode = self.default_mode or "rw"

        self.service = service
        self.service_attachments = {
            str(service.id): {
                "bind": bind,
                "mode": mode,
                "attached_at": timezone.now().isoformat(),
            }
        }
        self.save()

    def detach_from_service(self, service: Service = None):
        """
        Soft-detach: clear mount metadata but KEEP ownership (service FK).

        Quota is based on ownership, so size_mb still counts toward the
        service plan until the volume is released or deleted.

        Uses QuerySet.update to avoid any save()/clean() path that could
        re-populate service_attachments.
        """
        if service is not None and self.service_id and str(self.service_id) != str(service.id):
            return
        Volume.objects.filter(pk=self.pk).update(service_attachments={})
        self.service_attachments = {}
        # refresh in-memory
        try:
            self.refresh_from_db(fields=["service_attachments"])
        except Exception:
            pass

    def release_from_service(self, service: Service = None):
        """
        Hard-release: drop ownership so the volume no longer counts toward
        any service quota and can be attached elsewhere.
        """
        if service is not None and self.service_id and str(self.service_id) != str(service.id):
            return
        self.service = None
        self.service_attachments = {}
        self.released_at = timezone.now()
        self.reclaim_attempted_at = None
        self.reclaim_error = ""
        self.save(update_fields=[
            "service", "service_attachments", "released_at",
            "reclaim_attempted_at", "reclaim_error",
        ])

    def get_attached_services(self):
        """Return list of Service objects (0 or 1)."""
        if self.service_id:
            return Service.objects.filter(pk=self.service_id)
        return Service.objects.none()

    def get_bind_for_service(self, service: Service):
        if not service or str(service.id) != str(self.service_id or ""):
            return self.default_bind
        return (self.service_attachments or {}).get(str(service.id), {}).get(
            "bind", self.default_bind
        )

    def get_mode_for_service(self, service: Service):
        if not service or str(service.id) != str(self.service_id or ""):
            return self.default_mode
        return (self.service_attachments or {}).get(str(service.id), {}).get(
            "mode", self.default_mode
        )

    def is_attached_to_service(self, service: Service):
        """True if this service owns the volume (counts toward quota)."""
        return bool(service and str(service.id) == str(self.service_id or ""))

    def is_mounted_on_service(self, service: Service = None) -> bool:
        """True if mount metadata exists for the owner (or given) service."""
        if not self.service_id:
            return False
        if service is not None and str(service.id) != str(self.service_id):
            return False
        atts = self.service_attachments or {}
        return str(self.service_id) in atts

    def get_docker_volume_name(self):
        return canonical_volume_name(self.id, self.name)

    def __str__(self):
        return f"Volume: {self.name} ({self.size_mb} MB)"


# ---------------------------------------------------------------------------
# Service Sharing (group / user sharing with fine-grained rules)
# ---------------------------------------------------------------------------

class ServiceShare(BaseModel):
    """
    Share a service with a messenger group (Conversation) or directly with a user.
    The owner retains full control; members can only perform actions allowed by `rules`.
    """
    service = models.ForeignKey(
        Service,
        verbose_name=_("Service"),
        related_name="shares",
        on_delete=models.CASCADE,
    )
    # Exactly one of group / target_user should be set
    group = models.ForeignKey(
        "messenger.Conversation",
        verbose_name=_("Shared with Group"),
        related_name="shared_services",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text=_("Messenger group this service is shared into."),
    )
    target_user = models.ForeignKey(
        User,
        verbose_name=_("Shared with User"),
        related_name="received_service_shares",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    shared_by = models.ForeignKey(
        User,
        verbose_name=_("Shared by"),
        related_name="created_service_shares",
        on_delete=models.CASCADE,
    )
    # Fine-grained permissions the recipients may exercise.
    # Example:
    # {
    #   "can_view": true,
    #   "can_start": true,
    #   "can_stop": true,
    #   "can_restart": false,
    #   "can_deploy": false,
    #   "can_view_logs": true,
    #   "can_view_metrics": true,
    #   "can_attach_volume": false,
    #   "can_change_config": false
    # }
    rules = models.JSONField(
        _("Permission Rules"),
        default=dict,
        blank=True,
        help_text=_("JSON map of allowed actions for recipients of this share."),
    )
    is_active = models.BooleanField(_("Active"), default=True)
    note = models.CharField(_("Note"), max_length=255, blank=True, default="")
    # Optional expiry — after this time the share is treated as inactive
    expires_at = models.DateTimeField(
        _("Expires at"),
        null=True,
        blank=True,
        help_text=_("When set, share stops applying after this timestamp."),
    )
    # When True, only group owner/admin may use the shared service (members see it but cannot act)
    admin_only = models.BooleanField(
        _("Admins only"),
        default=False,
        help_text=_("If set, only group owner/admin participants may exercise rules."),
    )
    preset = models.CharField(
        _("Preset"),
        max_length=32,
        blank=True,
        default="",
        help_text=_("Optional preset name: viewer, operator, developer, ops."),
    )

    class Meta:
        verbose_name = _("Service Share")
        verbose_name_plural = _("Service Shares")
        indexes = [
            models.Index(fields=["service", "is_active"]),
            models.Index(fields=["group", "is_active"]),
            models.Index(fields=["target_user", "is_active"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(group__isnull=False, target_user__isnull=True)
                    | models.Q(group__isnull=True, target_user__isnull=False)
                ),
                name="service_share_exactly_one_target",
            ),
        ]

    def clean(self):
        super().clean()
        if bool(self.group_id) == bool(self.target_user_id):
            raise ValidationError(
                _("Exactly one of group or target_user must be set.")
            )
        if self.service_id and self.shared_by_id:
            if str(self.service.user_id) != str(self.shared_by_id):
                raise ValidationError(
                    _("Only the service owner can create a share.")
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        from services.share_permissions import normalize_rules
        self.rules = normalize_rules(self.rules)
        super().save(*args, **kwargs)

    def allows(self, action: str) -> bool:
        """Return True if the given action key is permitted by rules."""
        from services.share_permissions import normalize_rules
        rules = normalize_rules(self.rules or {})
        if action == "daily_deploy_limit":
            return int(rules.get(action) or 0) > 0
        return bool(rules.get(action, False))

    def __str__(self):
        target = self.group_id or self.target_user_id
        return f"Share({self.service_id} → {target})"



class ServiceShareMember(BaseModel):
    """
    Per-member permission overrides inside a group share.
    If no row exists for a participant, the parent ServiceShare.rules apply.
    """
    share = models.ForeignKey(
        ServiceShare,
        verbose_name=_("Share"),
        related_name="member_rules",
        on_delete=models.CASCADE,
    )
    user = models.ForeignKey(
        User,
        verbose_name=_("Member"),
        related_name="service_share_member_rules",
        on_delete=models.CASCADE,
    )
    rules = models.JSONField(
        _("Permission Rules"),
        default=dict,
        blank=True,
        help_text=_("Overrides parent share rules for this member only."),
    )
    is_enabled = models.BooleanField(
        _("Enabled"),
        default=True,
        help_text=_("If false, this member has no access despite being in the group."),
    )

    class Meta:
        verbose_name = _("Service Share Member Rule")
        verbose_name_plural = _("Service Share Member Rules")
        unique_together = ("share", "user")
        indexes = [
            models.Index(fields=["share", "user"]),
        ]

    def __str__(self):
        return f"ShareMember {self.share_id} → {self.user_id}"

    def effective_rules(self):
        from services.share_permissions import normalize_rules
        base = normalize_rules(self.share.rules if self.share_id else {})
        if not self.is_enabled:
            return {k: False for k in base}
        over = normalize_rules(self.rules or {})
        # Member override wins for keys they set; we store full map usually
        return over if self.rules else base


class ServiceShareEvent(BaseModel):
    """
    Audit / activity events for a shared service.
    These are also posted as system messages into the messenger group.
    """
    share = models.ForeignKey(
        ServiceShare,
        related_name="events",
        on_delete=models.CASCADE,
    )
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    action = models.CharField(max_length=64)  # start, stop, deploy, share, unshare, ...
    message = models.TextField(blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = _("Service Share Event")
        verbose_name_plural = _("Service Share Events")
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.action} on share {self.share_id}"


class ShellSession(BaseModel):
    """Short-lived, single-user shell session for a service."""

    class Status(models.TextChoices):
        ACTIVE = "active", _("Active")
        CLOSED = "closed", _("Closed")
        EXPIRED = "expired", _("Expired")

    class Mode(models.TextChoices):
        RESTRICTED = "restricted", _("Restricted")
        DEVELOPER = "developer", _("Developer")

    service = models.ForeignKey("services.Service", on_delete=models.CASCADE, related_name="shell_sessions")
    user = models.ForeignKey("users.User", on_delete=models.CASCADE, related_name="shell_sessions")
    token_hash = models.CharField(max_length=64, unique=True)
    platform = models.CharField(max_length=32)
    root_path = models.CharField(max_length=512, default="/app")
    workdir = models.CharField(max_length=512, default="/app")
    mode = models.CharField(max_length=16, choices=Mode.choices, default=Mode.RESTRICTED)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    last_used_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=("service", "status", "expires_at"))]
        # Concurrent active sessions are limited in application code via
        # SystemSetting ``shell.max_concurrent_sessions_per_service`` (Wagtail).

    def __str__(self):
        return f"Shell {self.service_id} / {self.user_id} / {self.status}"


class ShellAuditEvent(BaseModel):
    """Unified audit trail for every restricted-shell action.

    Commands, file edits, session lifecycle, and interactive PTY events all
    land here so the UI can show one chronological activity log.
    """

    class Action(models.TextChoices):
        SESSION_OPEN = "session_open", _("Session open")
        SESSION_CLOSE = "session_close", _("Session close")
        SESSION_REPLACE = "session_replace", _("Session replace")
        COMMAND = "command", _("Command")
        COMMAND_DRY_RUN = "command_dry_run", _("Command dry-run")
        FILE_READ = "file_read", _("File read")
        FILE_WRITE = "file_write", _("File write")
        FILE_DELETE = "file_delete", _("File delete")
        FILE_RENAME = "file_rename", _("File rename")
        FILE_MKDIR = "file_mkdir", _("File mkdir")
        INTERACTIVE_START = "interactive_start", _("Interactive start")
        INTERACTIVE_EXIT = "interactive_exit", _("Interactive exit")
        ENV_VIEW = "env_view", _("Env view")
        HEALTH_VIEW = "health_view", _("Health view")
        AUDIT_SEARCH = "audit_search", _("Audit search")
        AUDIT_DOWNLOAD = "audit_download", _("Audit download")

    service = models.ForeignKey(
        "services.Service", on_delete=models.CASCADE, related_name="shell_audit_events"
    )
    user = models.ForeignKey(
        "users.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="shell_audit_events"
    )
    session = models.ForeignKey(
        "services.ShellSession", on_delete=models.SET_NULL, null=True, blank=True, related_name="audit_events"
    )
    action = models.CharField(max_length=32, choices=Action.choices, db_index=True)
    command = models.TextField(blank=True, default="")
    path = models.CharField(max_length=1024, blank=True, default="")
    cwd = models.CharField(max_length=512, blank=True, default="")
    exit_code = models.IntegerField(null=True, blank=True)
    success = models.BooleanField(default=True)
    detail = models.TextField(blank=True, default="")
    meta = models.JSONField(default=dict, blank=True)
    # Short stdout/stderr preview for forensics (not full output).
    output_preview = models.TextField(blank=True, default="")

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("service", "-created_at")),
            models.Index(fields=("service", "action", "-created_at")),
            models.Index(fields=("user", "-created_at")),
        ]

    def __str__(self):
        return f"ShellAudit {self.action} service={self.service_id}"

class ServiceBillingSession(models.Model):
    """One continuous billable runtime interval for a service group.

    hourly_rate is snapshotted at session start. unbilled_amount carries
    sub-milli-Toman fractions so frequent polling does not introduce rounding
    drift. There can be only one open session per Service.
    """
    service = models.ForeignKey(Service, related_name="billing_sessions", on_delete=models.CASCADE)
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
        Service,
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
