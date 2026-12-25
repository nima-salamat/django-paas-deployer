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

from .service import Service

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
        "Service",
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
                from .service import Service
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
