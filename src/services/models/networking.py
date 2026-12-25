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

    service = models.ForeignKey("Service", related_name="endpoints", on_delete=models.CASCADE)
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
        "Service", related_name="port_reservations",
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
    service = models.ForeignKey("Service", related_name="network_attachments", on_delete=models.CASCADE)
    network = models.ForeignKey(PrivateNetwork, related_name="service_attachments", on_delete=models.CASCADE)
    alias = models.CharField(max_length=128, blank=True, default="")
    internal = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("service", "network"), name="uniq_service_network_attachment")
        ]
