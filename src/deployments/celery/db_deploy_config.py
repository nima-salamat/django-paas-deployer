"""Database deployment configuration and managed storage assembly."""

from __future__ import annotations

import logging
from typing import Any

from deploy.models import Deploy
from services.models import Service
from services.revisioning import materialize_revision_config
from deployments.common import parse_config
from deployments.common.exceptions import DeploymentValidationError

logger = logging.getLogger(__name__)

def _resolve_platform(deploy: Deploy) -> str:
    """config.platform -> service.plan.platform -> empty string."""
    # The Service Plan is the execution authority. Tenant config cannot
    # switch a deployment into another platform family (especially DB).
    plan = getattr(getattr(deploy, "service", None), "plan", None)
    if plan is not None and getattr(plan, "platform", None):
        return str(plan.platform).strip().lower()
    return ""


def _collect_service_volumes(service: Service) -> list[dict]:
    """
    Resolve volumes attached to a service without assuming a reverse
    relation named ``volumes`` exists on the Service model.
    """
    volumes: list[dict] = []
    seen: set[str] = set()

    def _add(vol) -> None:
        is_mounted = getattr(vol, "is_mounted_on_service", None)
        if callable(is_mounted) and not is_mounted(service):
            return
        # Prefer the Docker volume name (vol-{id}-{name}), matching
        # deploy_service / signals.  Fall back to the human name only if
        # the helper is missing.
        getter = getattr(vol, "get_docker_volume_name", None)
        if callable(getter):
            try:
                name = getter()
            except Exception:
                name = getattr(vol, "name", None)
        else:
            name = getattr(vol, "name", None)
        if not name or name in seen:
            return
        bind = getattr(vol, "bind", None) or getattr(vol, "default_bind", None)
        mode = (
            getattr(vol, "mode", None)
            or getattr(vol, "default_mode", None)
            or "rw"
        )
        attachments = getattr(vol, "service_attachments", None) or {}
        if isinstance(attachments, dict):
            att = attachments.get(str(service.pk)) or {}
            bind = att.get("bind") or bind
            mode = att.get("mode") or mode
        if not bind:
            return
        seen.add(name)
        volumes.append({"source": name, "target": bind, "mode": mode or "rw"})

    rel = getattr(service, "volumes", None)
    if rel is not None and hasattr(rel, "all"):
        try:
            for vol in rel.all():
                _add(vol)
        except Exception:
            logger.exception(
                "service.volumes.all() failed for service %s", service.pk
            )

    if not volumes:
        try:
            from django.db.models import Q
            from services.models import Volume  # type: ignore

            qs = Volume.objects.filter(
                Q(service_id=service.pk)
                | Q(service_attachments__has_key=str(service.pk))
            )
            for vol in qs:
                _add(vol)
        except Exception:
            logger.debug(
                "Volume model query unavailable for service %s; skipping",
                service.pk, exc_info=True,
            )

    return volumes


# ---------------------------------------------------------------------------
# Default-data-volume auto-creation for DB deploys
# ---------------------------------------------------------------------------
#
# When a database service has NO Volume attached in the Django registry
# (the user's PostgreSQL), the deploy would otherwise fall back to an
# anonymous Docker volume — which works, but loses all data the moment the
# container is removed (rebuild, host reboot, etc.).
#
# To prevent silent data loss, every DB deploy now auto-creates a named
# Volume record in the Django registry (services.Volume) AND binds it to
# the platform's data directory.  The Volume is owned exclusively by the
# service (FK + service_attachments), respects the plan's max_storage
# quota, and is reused on subsequent deploys.

# Platform → (container data path, default size in MB)
_DB_DEFAULT_DATA_PATHS: dict[str, tuple[str, int]] = {
    "mysql":      ("/var/lib/mysql",           1024),
    "mariadb":    ("/var/lib/mysql",           1024),
    "postgresql": ("/var/lib/postgresql/data", 1024),
    "postgres":   ("/var/lib/postgresql/data", 1024),
    "mongodb":    ("/data/db",                 2048),
    "mongo":      ("/data/db",                 2048),
    "redis":      ("/data",                     256),
    "oracle":     ("/opt/oracle/oradata",      2048),
}


def _ensure_default_db_volume(platform: str, service: Service) -> dict | None:
    """Create/reuse registry-backed persistent DB storage or fail deployment.

    Database data is persistent by contract. A quota or provisioning failure
    must never fall back to an anonymous Docker volume.
    """
    p = str(platform or "").lower().strip()
    if p not in _DB_DEFAULT_DATA_PATHS:
        return None
    default_bind, default_size_mb = _DB_DEFAULT_DATA_PATHS[p]

    from services.models import Volume

    existing = None
    for candidate in Volume.objects.filter(service_id=service.pk).order_by("created_at"):
        if not candidate.is_mounted_on_service(service):
            continue
        if str(candidate.get_bind_for_service(service) or "").rstrip("/") == default_bind.rstrip("/"):
            existing = candidate
            break
    if existing is not None:
        return {
            "source": existing.get_docker_volume_name(),
            "target": existing.get_bind_for_service(service),
            "mode": existing.get_mode_for_service(service) or "rw",
        }

    ok, msg = service.can_allocate_storage(default_size_mb)
    size_mb = default_size_mb
    if not ok:
        remaining = max(0, int(service.get_remaining_storage_mb()))
        if remaining >= 128:
            size_mb = remaining
            logger.info(
                "DB default volume for service %s reduced from %d MB to %d MB to fit logical quota.",
                service.pk, default_size_mb, size_mb,
            )
        else:
            from deployments.common.exceptions import DeploymentValidationError
            raise DeploymentValidationError(
                f"Persistent database storage requires {default_size_mb} MB but service {service.pk} has only {remaining} MB remaining.",
                stage="volume_creation",
                details={
                    "service_id": str(service.pk),
                    "requested_mb": default_size_mb,
                    "remaining_mb": remaining,
                    "quota_error": msg,
                    "persistence_required": True,
                },
            )

    service_token = str(getattr(service, "pk", "")).replace("-", "").lower()[:10]
    name = f"db-{service_token}-data"[:32]
    try:
        volume = Volume.objects.create(
            name=name,
            user=service.user,
            service=service,
            service_attachments={str(service.pk): {"bind": default_bind, "mode": "rw"}},
            default_bind=default_bind,
            default_mode="rw",
            size_mb=size_mb,
        )
    except Exception as exc:
        raise DeploymentValidationError(
            "Persistent database storage could not be registered for this service.",
            stage="volume_creation",
            details={
                "service_id": str(service.pk),
                "requested_mb": size_mb,
                "exception_type": type(exc).__name__,
                "technical_message": str(exc),
                "persistence_required": True,
            },
        ) from exc

    logger.info(
        "Auto-created managed DB volume '%s' (%d MB) for service %s platform=%s.",
        volume.name, size_mb, service.pk, p,
    )
    return {
        "source": volume.get_docker_volume_name(),
        "target": default_bind,
        "mode": "rw",
    }

def _build_db_cfg(deploy: Deploy, service: Service) -> dict[str, Any]:
    """Build DB runtime config from the immutable ServiceRevision."""
    revision_cfg = materialize_revision_config(deploy.revision) if getattr(deploy, "revision_id", None) else parse_config(getattr(deploy, "config", None))
    cfg: dict[str, Any] = dict(revision_cfg or {})

    platform = _resolve_platform(deploy)
    if platform:
        cfg["platform"] = platform

    if platform in ("mysql", "mariadb"):
        if not str(cfg.get("root_password") or "").strip() and str(cfg.get("password") or "").strip():
            cfg["root_password"] = str(cfg["password"]).strip()
        # If username is set but app password empty, reuse root so MYSQL_PASSWORD
        # is never blank when MYSQL_USER is present.
        if (
            str(cfg.get("username") or "").strip()
            and not str(cfg.get("password") or "").strip()
            and str(cfg.get("root_password") or "").strip()
        ):
            cfg["password"] = str(cfg["root_password"]).strip()
        logger.info(
            "DB cfg built for deploy=%s platform=%s keys=%s "
            "has_root=%s has_password=%s has_user=%s has_db=%s",
            getattr(deploy, "pk", None),
            platform,
            sorted(cfg.keys()),
            bool(str(cfg.get("root_password") or "").strip()),
            bool(str(cfg.get("password") or "").strip()),
            bool(str(cfg.get("username") or "").strip()),
            bool(str(cfg.get("database") or "").strip()),
        )

    plan = getattr(service, "plan", None)
    if plan is not None:
        if cfg.get("max_cpu") is None and getattr(plan, "max_cpu", None) is not None:
            cfg["max_cpu"] = plan.max_cpu
        if cfg.get("max_ram") is None and getattr(plan, "max_ram", None) is not None:
            cfg["max_ram"] = plan.max_ram

    # Networks: always use the Docker-side name from PrivateNetwork
    # (get_docker_network_name → "net-{idhex}-{name}"), same pattern as
    # get_docker_service_name / get_docker_volume_name for containers/volumes.
    # Using PrivateNetwork.name alone does not match the real Docker network
    # and leaves the DB container unreachable from other services.
    networks: list[str] = []
    seen_nets: set[str] = set()

    def _add_net(name: str) -> None:
        n = str(name or "").strip()
        if n and n not in seen_nets:
            seen_nets.add(n)
            networks.append(n)

    for n in cfg.get("networks") or []:
        if isinstance(n, str):
            _add_net(n)
        elif isinstance(n, dict):
            _add_net(n.get("name") or n.get("network") or "")

    net = getattr(service, "network", None)
    if net is not None:
        docker_net = None
        getter = getattr(net, "get_docker_network_name", None)
        if callable(getter):
            try:
                docker_net = getter()
            except Exception:
                logger.exception(
                    "get_docker_network_name failed for service %s network",
                    getattr(service, "pk", None),
                )
        if not docker_net:
            docker_net = getattr(net, "name", None)
        if docker_net:
            # Ensure private network is first so it is the primary DNS domain.
            if docker_net in seen_nets:
                networks.remove(docker_net)
                seen_nets.discard(docker_net)
            networks.insert(0, str(docker_net))
            seen_nets.add(str(docker_net))

    public_db = bool(cfg.get("public") or cfg.get("public_host") or cfg.get("expose_public"))
    if public_db:
        _add_net("proxy_net")
    cfg["networks"] = networks
    logger.info(
        "DB networks for service=%s: %s",
        getattr(service, "pk", None),
        networks,
    )

    if not cfg.get("volumes"):
        vols = _collect_service_volumes(service)
        if vols:
            cfg["volumes"] = vols

    if platform in _DB_DEFAULT_DATA_PATHS:
        auto_vol = _ensure_default_db_volume(platform, service)
        if auto_vol:
            volumes = list(cfg.get("volumes") or [])
            data_target = str(auto_vol.get("target") or "").rstrip("/")
            already_mounted = any(
                isinstance(item, dict)
                and str(item.get("target") or item.get("bind") or "").rstrip("/") == data_target
                for item in volumes
            )
            if not already_mounted:
                volumes.append(auto_vol)
            cfg["volumes"] = volumes

    return cfg


