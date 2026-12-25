"""Repair public routes from an immutable Ready App installation snapshot."""

from __future__ import annotations

import logging

from .models import ApplicationInstance
from .plan import ApplicationPlan
from services.models import Service, ServiceEndpoint

logger = logging.getLogger(__name__)

def ensure_public_endpoints(instance: ApplicationInstance, plan: ApplicationPlan, *, runtime_factory, logger) -> int:
    """Repair missing platform-managed public endpoints from persisted installation metadata.

    Recovery must remain tied to the installation-time contract. The current
    catalog may have changed since this application was installed.
    """
    snapshot = dict(instance.definition_snapshot or {})
    variant = (snapshot.get("variants") or {}).get(str(instance.variant_id)) or {}
    document = variant.get("compose_document") if isinstance(variant, dict) else None
    raw_services = (
        (document or {}).get("services")
        if isinstance(document, dict)
        else None
    )
    legacy_services = {
        str(raw.get("key") or ""): raw
        for raw in (variant.get("services") or [])
        if isinstance(raw, dict) and raw.get("key")
    }

    from services.ports import sync_endpoint_reservation

    repaired = 0
    for spec in plan.services:
        service = (
            Service.objects
            .filter(
                application_binding__instance_id=instance.pk,
                application_binding__service_key=spec.key,
            )
            .select_related("plan")
            .first()
        )
        if service is None:
            continue

        existing_public_endpoints = list(
            service.endpoints.filter(
                enabled=True,
                exposure="public",
            ).order_by("name")
        )
        if existing_public_endpoints:
            # Older Ready App installations persisted a web port as
            # protocol=tcp even though no host port was published. Such an
            # endpoint cannot pass the HTTP-family route filter, so Traefik
            # never received router labels. Normalize this impossible raw
            # TCP shape and reconcile live Swarm labels/network membership.
            normalized_legacy_web = False
            for endpoint in existing_public_endpoints:
                if endpoint.protocol == "tcp" and endpoint.published_port is None:
                    endpoint.protocol = "https" if endpoint.tls else "http"
                    endpoint.save(update_fields=["protocol", "updated_at"])
                    sync_endpoint_reservation(endpoint)
                    normalized_legacy_web = True

            if normalized_legacy_web:
                repaired += 1
                try:
                    from deployments.core.swarm import SwarmRuntime
                    runtime_factory().reconcile_public_routing(
                        service_name=service.get_docker_service_name(),
                        service_id=str(service.pk),
                        endpoints=service.endpoints.filter(
                            enabled=True,
                            exposure="public",
                        ).order_by("name"),
                        networks=(
                            [service.network.get_docker_network_name()]
                            if getattr(service, "network", None) is not None
                            else []
                        ),
                    )
                except Exception:
                    logger.exception(
                        "Ready App %s failed to repair legacy public routing for service %s.",
                        str(instance.pk),
                        service.pk,
                    )
            continue

        public = False
        target_port = None

        # Read public endpoint metadata from the exact definition captured
        # when this application was installed.
        if isinstance(raw_services, dict) and spec.key in raw_services:
            raw = raw_services.get(spec.key) or {}
            metadata = raw.get("x-passdeployer") or {}
            public = bool(metadata.get("public"))
            ports = raw.get("ports") or raw.get("expose") or []
            if ports:
                first = ports[0]
                if isinstance(first, dict):
                    target_port = first.get("target") or first.get("published")
                elif isinstance(first, int):
                    target_port = first
                else:
                    text_value = str(first)
                    target_port = int(text_value.split(":")[-1].split("/")[0])
            if not public:
                public = spec.key in set(
                    str(item)
                    for item in (
                        (variant.get("compose_metadata") or {}).get("public_services")
                        or []
                    )
                )
        else:
            raw = legacy_services.get(spec.key)
            if raw is not None:
                public = bool(raw.get("public"))
                target_port = raw.get("port")

        # Older installations may not have retained a full catalog variant.
        # Their already-materialized runtime_config is still installation
        # state and is safer than loading today's catalog.
        runtime_config = dict(service.runtime_config or {})
        if not public and runtime_config.get("public") is not None:
            public = bool(runtime_config.get("public"))
        if target_port in (None, ""):
            target_port = runtime_config.get("port")

        if not public:
            continue

        try:
            target_port = int(target_port or 0)
        except (TypeError, ValueError):
            target_port = 0

        # Never invent a target port during recovery.
        if target_port <= 0:
            continue

        from services.serializers import _service_host
        host = str(_service_host(service) or "").strip()
        if not host:
            continue

        endpoint, _ = ServiceEndpoint.objects.update_or_create(
            service=service,
            name=f"port-{target_port}-tcp",
            defaults={
                "target_port": target_port,
                "published_port": None,
                "protocol": "https",
                "exposure": "public",
                "hostname": host,
                "path": "",
                "tls": True,
                "enabled": True,
                "metadata": {
                    "catalog_service_key": spec.key,
                    "repaired_by": "ready_app_supervisor",
                },
            },
        )
        sync_endpoint_reservation(endpoint)

        # Existing Ready App installations created before public endpoint
        # support may already have a live Swarm service without proxy_net
        # membership or Traefik labels. Repair the live service once at the
        # same moment we reconstruct its missing endpoint.
        try:
            from deployments.core.swarm import SwarmRuntime
            runtime_factory().reconcile_public_routing(
                service_name=service.get_docker_service_name(),
                service_id=str(service.pk),
                endpoints=service.endpoints.filter(
                    enabled=True,
                    exposure="public",
                ).order_by("name"),
                networks=(
                    [service.network.get_docker_network_name()]
                    if getattr(service, "network", None) is not None
                    else []
                ),
            )
        except Exception:
            logger.exception(
                "Ready App %s failed to repair live public routing for service %s.",
                str(instance.pk),
                service.pk,
            )
        repaired += 1

    return repaired

