"""Registry-owned application volume materialization for deployments."""
from __future__ import annotations

import logging
import re

from deploy.models import Deploy
from deployments.common.exceptions import DeploymentValidationError
from deployments.core.types import VolumeSpec
from services.models import Volume

logger = logging.getLogger(__name__)


class DeploymentVolumeResolver:
    _LARAVEL_DEFAULT_VOLUMES = (
        ("storage", "/var/www/html/storage", 512),
        ("bootstrap-cache", "/var/www/html/bootstrap/cache", 128),
    )
    _LARAVEL_SQLITE_VOLUME = ("database", "/var/www/html/database", 256)

    @staticmethod
    def _get_volumes_for_service(service):
        return Volume.objects.filter(service_id=service.pk)

    @classmethod
    def _ensure_laravel_volumes(
        cls, service, platform: str, *, db_connection: str | None = None
    ) -> None:
        """
        Auto-create storage / bootstrap-cache (+ database for sqlite).
        """
        p = (platform or "").lower().strip()
        if p not in ("laravel", "php", "lumen", "symfony"):
            return
        wanted = list(cls._LARAVEL_DEFAULT_VOLUMES)
        dbc = (db_connection or "").strip().lower()
        if dbc in ("", "sqlite"):
            wanted.append(cls._LARAVEL_SQLITE_VOLUME)

        existing = list(cls._get_volumes_for_service(service))
        existing_binds = set()
        for vol in existing:
            if not vol.is_mounted_on_service(service):
                continue
            att = (vol.service_attachments or {}).get(str(service.id)) or {}
            bind = att.get("bind") or ""
            if bind:
                existing_binds.add(bind.rstrip("/"))

        for short, bind, size_mb in wanted:
            if bind.rstrip("/") in existing_binds:
                continue
            # Unique volume name within 32 chars
            try:
                sid = service.id.hex[:6]
            except Exception:
                sid = str(service.pk)[:6]
            name = f"lv-{sid}-{short}"[:32]
            # Quota: skip if plan cannot allocate
            try:
                ok, msg = service.can_allocate_storage(size_mb)
                if not ok:
                    raise DeploymentValidationError(
                        f"Persistent volume '{name}' cannot be allocated within the service storage quota.",
                        stage="volume_creation",
                        details={
                            "service_id": str(service.pk),
                            "volume": name,
                            "requested_mb": size_mb,
                            "quota_error": msg,
                            "persistence_required": True,
                        },
                    )
            except DeploymentValidationError:
                raise
            except Exception as exc:
                raise DeploymentValidationError(
                    "Persistent volume quota could not be verified.",
                    stage="volume_creation",
                    details={
                        "service_id": str(service.pk),
                        "requested_mb": size_mb,
                        "exception_type": type(exc).__name__,
                        "technical_message": str(exc),
                    },
                ) from exc
            try:
                vol = Volume.objects.create(
                    name=name,
                    user_id=service.user_id,
                    service=service,
                    service_attachments={
                        str(service.id): {
                            "bind": bind,
                            "mode": "rw",
                        }
                    },
                    default_bind=bind,
                    default_mode="rw",
                    size_mb=size_mb,
                )
                logger.info(
                    "Auto-created Laravel volume %s → %s (%s MB) for service %s",
                    vol.name, bind, size_mb, service.pk,
                )
            except Exception as exc:
                raise DeploymentValidationError(
                    f"Persistent volume '{name}' could not be registered.",
                    stage="volume_creation",
                    details={
                        "service_id": str(service.pk),
                        "volume": name,
                        "requested_mb": size_mb,
                        "exception_type": type(exc).__name__,
                        "technical_message": str(exc),
                        "persistence_required": True,
                    },
                ) from exc

    @classmethod
    def _ensure_docker_source_volumes(cls, service, volume_defs: list[dict]) -> None:
        """Materialize Compose named volumes as registry-owned PassDeployer volumes."""
        if not volume_defs:
            return
        for item in volume_defs[:8]:
            target = str(item.get("target") or "").strip()
            compose_name = str(item.get("compose_name") or "").strip()
            mode = str(item.get("mode") or "rw").lower()
            if not target:
                continue
            existing = service.volumes.filter(default_bind=target).order_by("created_at").first()
            if existing is not None and existing.is_mounted_on_service(service):
                continue
            safe_name = re.sub(r"[^a-z0-9_.-]+", "-", compose_name.lower()).strip("-") or "data"
            volume_name = f"dv-{service.id.hex[:8]}-{safe_name}"[:32]
            size_mb = 256
            ok, msg = service.can_allocate_storage(size_mb)
            if not ok:
                raise DeploymentValidationError(
                    f"Compose persistent volume '{compose_name or target}' cannot be allocated within the service storage quota.",
                    stage="volume_creation",
                    details={
                        "service_id": str(service.pk),
                        "compose_volume": compose_name,
                        "target": target,
                        "requested_mb": size_mb,
                        "quota_error": msg,
                    },
                )
            Volume.objects.create(
                name=volume_name,
                user_id=service.user_id,
                service=service,
                service_attachments={
                    str(service.id): {
                        "bind": target,
                        "mode": "ro" if mode in {"ro", "readonly"} else "rw",
                    }
                },
                default_bind=target,
                default_mode="r" if mode in {"ro", "readonly"} else "rw",
                size_mb=size_mb,
            )
            logger.info(
                "Registered Docker Compose named volume %s -> %s for service %s.",
                volume_name, target, service.pk,
            )

    @staticmethod
    def _volume_specs(deploy_item: Deploy, platform: str | None = None) -> list:
        service = deploy_item.service
        service_id = str(service.id)

        # Ensure Laravel writable paths exist as named volumes
        try:
            cfg = {}
            raw = getattr(deploy_item, "config", None)
            if isinstance(raw, dict):
                cfg = raw
            elif isinstance(raw, str) and raw.strip():
                import json as _json
                try:
                    cfg = _json.loads(raw) or {}
                except Exception:
                    cfg = {}
            plat = (platform or str(cfg.get("platform") or "")).lower()
            if plat == "docker":
                cls_source_volumes = cfg.get("docker_source_volumes") or []
                if isinstance(cls_source_volumes, list):
                    DeploymentVolumeResolver._ensure_docker_source_volumes(
                        service, cls_source_volumes
                    )
            cfg_db = ""
            env_cfg = cfg.get("env") or cfg.get("environment") or {}
            if isinstance(env_cfg, dict):
                cfg_db = str(env_cfg.get("DB_CONNECTION") or "")
            cfg_db = cfg_db or str(
                cfg.get("db_connection") or cfg.get("database") or ""
            )
            DeploymentVolumeResolver._ensure_laravel_volumes(
                service, plat, db_connection=cfg_db
            )
        except DeploymentValidationError:
            raise
        except Exception as exc:
            raise DeploymentValidationError(
                "Persistent application storage could not be prepared.",
                stage="volume_creation",
                details={
                    "service_id": str(service.id),
                    "exception_type": type(exc).__name__,
                    "technical_message": str(exc),
                },
            ) from exc

        specs = []
        for volume in DeploymentVolumeResolver._get_volumes_for_service(service):
            if not volume.is_mounted_on_service(service):
                continue
            attachments = getattr(volume, "service_attachments", None) or {}
            if not isinstance(attachments, dict):
                attachments = {}
            attrs = attachments.get(service_id) or {}
            if not isinstance(attrs, dict):
                attrs = {}

            bind = (
                attrs.get("bind")
                or getattr(volume, "default_bind", None)
                or getattr(volume, "bind", None)
            )
            mode = (
                attrs.get("mode")
                or getattr(volume, "default_mode", None)
                or getattr(volume, "mode", None)
                or "rw"
            )

            if not bind:
                logger.warning(
                    "Skipping volume '%s' for service %s: no bind path configured.",
                    getattr(volume, "name", volume.pk), service_id,
                )
                continue

            specs.append(
                VolumeSpec(
                    source=volume.get_docker_volume_name(),
                    target=bind,
                    mode=mode,
                    mount_type="volume",
                    size_mb=getattr(volume, "size_mb", None),
                )
            )
        return specs
