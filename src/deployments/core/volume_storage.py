"""Conservative storage capability and real Docker volume usage inspection.

Volume.size_mb is declared logical capacity. It is never treated as physical usage
or proof of a hard storage limit. Docker Engine system-df is used for measurements.
"""

from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Mapping

from deployments.common.docker_identity import canonical_volume_name

CAPACITY_HARD_ENFORCED = "HARD_ENFORCED"
CAPACITY_MONITORED_ONLY = "MONITORED_ONLY"
CAPACITY_UNSUPPORTED = "UNSUPPORTED"
CAPACITY_UNKNOWN = "UNKNOWN"  # Measurement failed; enforcement capability is reported separately.
REQUESTED_HARD_ENFORCED = "HARD_ENFORCED"
REQUESTED_MONITORED_ONLY = "MONITORED_ONLY"

# Compatibility names for older log/event consumers.
CAPACITY_LOGICAL_ONLY = CAPACITY_MONITORED_ONLY
CAPACITY_UNENFORCED = CAPACITY_UNSUPPORTED

USAGE_NORMAL = "normal"
USAGE_WARNING = "warning"
USAGE_CRITICAL = "critical"
USAGE_UNKNOWN = "usage_unavailable"

@dataclass(frozen=True)
class StorageCapabilities:
    supports_usage_reporting: bool
    supports_hard_capacity: bool
    supports_resize: bool
    scope: str
    capacity_mode: str

@dataclass(frozen=True)
class VolumeUsage:
    volume: str
    declared_capacity_bytes: int | None
    actual_used_bytes: int | None
    usage_percent: float | None
    usage_state: str
    threshold_percent: float
    driver: str
    scope: str
    enforced: bool
    capacity_mode: str
    usage_available: bool
    error: str | None = None

def volume_usage_warning_percent() -> float:
    try:
        try:
            from core.settings_service import volume_usage_warning_percent
            value = volume_usage_warning_percent()
        except Exception:
            from django.conf import settings
            value = getattr(settings, "VOLUME_USAGE_WARNING_PERCENT", 90)
    except Exception:
        value = 90
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 90.0
    return max(1.0, min(99.0, value))

def storage_capabilities(driver: str, scope: str | None = None) -> StorageCapabilities:
    normalized = str(driver or "local").strip().lower() or "local"
    normalized_scope = str(scope or "").strip().lower()
    if not normalized_scope:
        normalized_scope = "local" if normalized == "local" else "unknown"
    known_local = normalized == "local"
    return StorageCapabilities(
        supports_usage_reporting=known_local,
        supports_hard_capacity=False,
        supports_resize=False,
        scope="local" if normalized_scope == "local" else normalized_scope,
        capacity_mode=CAPACITY_MONITORED_ONLY if known_local else CAPACITY_UNSUPPORTED,
    )


def validate_enforcement_request(driver: str, requested_mode: str) -> StorageCapabilities:
    """Resolve a requested mode and reject unsupported hard quotas explicitly."""
    mode = str(requested_mode or REQUESTED_MONITORED_ONLY).strip().upper()
    if mode not in {REQUESTED_HARD_ENFORCED, REQUESTED_MONITORED_ONLY}:
        raise ValueError(f"Unsupported storage enforcement request {mode!r}.")
    capabilities = storage_capabilities(driver)
    if mode == REQUESTED_HARD_ENFORCED and not capabilities.supports_hard_capacity:
        raise ValueError(
            f"Storage backend {driver!r} cannot guarantee hard quota enforcement; "
            f"its actual enforcement mode is {capabilities.capacity_mode}."
        )
    return capabilities

def _records(raw: Any) -> list[Mapping[str, Any]]:
    if not isinstance(raw, Mapping):
        return []
    records = raw.get("VolumesUsage")
    if records is None:
        records = raw.get("Volumes")
    return [item for item in records if isinstance(item, Mapping)] if isinstance(records, list) else []

def _name(record: Mapping[str, Any]) -> str:
    return str(record.get("Name") or record.get("name") or "").strip()

def _used_bytes(record: Mapping[str, Any]) -> int | None:
    usage = record.get("UsageData") or record.get("Usage")
    value = usage.get("Size") if isinstance(usage, Mapping) else None
    if value is None and isinstance(usage, Mapping):
        value = usage.get("size")
    if value is None:
        value = record.get("Size")
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return None if value < 0 else value

def inspect_volume_usage(client, volume_name: str, declared_mb: int | None, *, threshold_percent: float | None = None) -> VolumeUsage:
    threshold = volume_usage_warning_percent() if threshold_percent is None else max(1.0, min(99.0, float(threshold_percent)))
    declared_bytes = int(declared_mb) * 1024 * 1024 if declared_mb is not None and int(declared_mb) > 0 else None
    try:
        docker_volume = client.volumes.get(volume_name)
        attrs = getattr(docker_volume, "attrs", {}) or {}
        driver = str(attrs.get("Driver") or "local").strip() or "local"
        scope = str(attrs.get("Scope") or "").strip().lower() or ("local" if driver == "local" else "unknown")
        capabilities = storage_capabilities(driver, scope)
    except Exception as exc:
        return VolumeUsage(volume_name, declared_bytes, None, None, USAGE_UNKNOWN, threshold, "unknown", "unknown", False, CAPACITY_UNKNOWN, False, f"{type(exc).__name__}: {exc}")
    try:
        raw = client.df()
        record = next((item for item in _records(raw) if _name(item) == volume_name), None)
        used = _used_bytes(record) if record is not None else None
        if used is None or declared_bytes is None:
            return VolumeUsage(volume_name, declared_bytes, used, None, USAGE_UNKNOWN, threshold, driver, capabilities.scope, capabilities.supports_hard_capacity, capabilities.capacity_mode, used is not None, None if used is not None else "Docker did not provide a measurable usage value.")
        percent = (used / declared_bytes) * 100.0
        state = USAGE_CRITICAL if percent >= 100.0 else USAGE_WARNING if percent >= threshold else USAGE_NORMAL
        return VolumeUsage(volume_name, declared_bytes, used, round(percent, 2), state, threshold, driver, capabilities.scope, capabilities.supports_hard_capacity, capabilities.capacity_mode, True)
    except Exception as exc:
        return VolumeUsage(volume_name, declared_bytes, None, None, USAGE_UNKNOWN, threshold, driver, capabilities.scope, capabilities.supports_hard_capacity, capabilities.capacity_mode, False, f"{type(exc).__name__}: {exc}")


def inspect_volumes_usage(client, volumes, *, threshold_percent: float | None = None) -> dict[str, VolumeUsage]:
    """Inspect many volumes with one Docker volume-list and one system-df call."""
    threshold = volume_usage_warning_percent() if threshold_percent is None else max(1.0, min(99.0, float(threshold_percent)))
    try:
        docker_rows = list(client.volumes.list())
        by_name = {
            str(getattr(item, "name", "") or (getattr(item, "attrs", {}) or {}).get("Name") or ""): item
            for item in docker_rows
        }
        usage_by_name = {_name(item): _used_bytes(item) for item in _records(client.df()) if _name(item)}
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        return {
            str(name): VolumeUsage(
                str(name),
                int(declared_mb) * 1024 * 1024 if declared_mb and int(declared_mb) > 0 else None,
                None, None, USAGE_UNKNOWN, threshold, "unknown", "unknown", False,
                CAPACITY_UNKNOWN, False, error,
            )
            for name, declared_mb in volumes
        }

    result = {}
    for name, declared_mb in volumes:
        name = str(name)
        declared_bytes = int(declared_mb) * 1024 * 1024 if declared_mb is not None and int(declared_mb) > 0 else None
        raw = by_name.get(name)
        if raw is None:
            result[name] = VolumeUsage(name, declared_bytes, None, None, USAGE_UNKNOWN, threshold, "unknown", "unknown", False, CAPACITY_UNKNOWN, False, "Docker volume was not found on the connected daemon.")
            continue
        attrs = getattr(raw, "attrs", {}) or {}
        driver = str(attrs.get("Driver") or "local").strip() or "local"
        scope = str(attrs.get("Scope") or "").strip().lower() or ("local" if driver == "local" else "unknown")
        capabilities = storage_capabilities(driver, scope)
        used = usage_by_name.get(name)
        if used is None or declared_bytes is None:
            result[name] = VolumeUsage(name, declared_bytes, used, None, USAGE_UNKNOWN, threshold, driver, capabilities.scope, capabilities.supports_hard_capacity, capabilities.capacity_mode, used is not None, None if used is not None else "Docker did not provide a measurable usage value.")
            continue
        percent = used / declared_bytes * 100.0
        state = USAGE_CRITICAL if percent >= 100.0 else USAGE_WARNING if percent >= threshold else USAGE_NORMAL
        result[name] = VolumeUsage(name, declared_bytes, used, round(percent, 2), state, threshold, driver, capabilities.scope, capabilities.supports_hard_capacity, capabilities.capacity_mode, True)
    return result


def usage_details(usage: VolumeUsage) -> dict[str, Any]:
    mb = 1024 * 1024
    return {
        "volume": usage.volume,
        "declared_mb": round(usage.declared_capacity_bytes / mb, 2) if usage.declared_capacity_bytes is not None else None,
        "used_bytes": usage.actual_used_bytes,
        "used_mb": round(usage.actual_used_bytes / mb, 2) if usage.actual_used_bytes is not None else None,
        "usage_percent": usage.usage_percent,
        "threshold_percent": usage.threshold_percent,
        "usage_state": usage.usage_state,
        "driver": usage.driver,
        "scope": usage.scope,
        "enforced": usage.enforced,
        "capacity_mode": usage.capacity_mode,
        "enforcement_mode": usage.capacity_mode,
        "usage_available": usage.usage_available,
        "error": usage.error,
    }


def docker_volume_matches_registry(raw_volume, volume, *, service_id=None, application_id=None) -> bool:
    """Require stable Docker identity labels before deleting tenant data."""
    labels = dict((getattr(raw_volume, "attrs", {}) or {}).get("Labels") or {})
    if labels.get("managed-by") != "django-paas-deployer":
        return False
    if labels.get("passdeployer.volume") != str(volume.pk):
        return False
    if labels.get("passdeployer.user") != str(volume.user_id):
        return False
    # Docker volume labels are immutable. A user may release a volume and
    # attach it to another service; the registry's current FK is authoritative
    # for that transfer while the original service label remains provenance.
    if service_id is not None and not labels.get("passdeployer.service"):
        return False
    if application_id is not None and not labels.get("passdeployer.application"):
        return False
    return True


def inspect_registry_volume(volume) -> dict[str, Any]:
    """Return the latest stored snapshot; never contact Docker in an API read."""
    from django.utils import timezone
    name = volume.get_docker_volume_name()
    declared_mb = int(volume.size_mb)
    declared_bytes = declared_mb * 1024 * 1024 if declared_mb > 0 else None
    driver = str(getattr(volume, "storage_driver", "unknown") or "unknown")
    scope = str(getattr(volume, "storage_scope", "unknown") or "unknown")
    capabilities = storage_capabilities(driver, scope)
    used = getattr(volume, "storage_usage_bytes", None)
    measured_at = getattr(volume, "storage_usage_measured_at", None)
    snapshot_state = str(getattr(volume, "storage_usage_state", "unknown") or "unknown")
    stale = (
        snapshot_state != "fresh"
        or not measured_at
        or (timezone.now() - measured_at).total_seconds() > 900
    )
    percent = (float(used) / declared_bytes * 100) if used is not None and declared_bytes else None
    threshold = volume_usage_warning_percent()
    if stale:
        usage_state = "stale" if snapshot_state == "fresh" else snapshot_state
    elif percent is None:
        usage_state = USAGE_UNKNOWN
    else:
        usage_state = USAGE_CRITICAL if percent >= 100 else USAGE_WARNING if percent >= threshold else USAGE_NORMAL
    details = {
        "volume": name,
        "declared_mb": declared_mb,
        "used_bytes": used,
        "used_mb": round(used / (1024 * 1024), 2) if used is not None else None,
        "usage_percent": round(percent, 2) if percent is not None else None,
        "threshold_percent": threshold,
        "usage_state": usage_state,
        "snapshot_state": "stale" if stale and snapshot_state == "fresh" else snapshot_state,
        "driver": driver,
        "scope": scope,
        "enforced": capabilities.supports_hard_capacity,
        "capacity_mode": capabilities.capacity_mode,
        "enforcement_mode": capabilities.capacity_mode,
        "usage_available": used is not None and not stale and snapshot_state == "fresh",
        "error": str(getattr(volume, "storage_usage_error", "") or "") or None,
    }
    runtime_state = str(getattr(volume, "storage_runtime_state", "unknown") or "unknown")
    attachment_rows = list(getattr(volume, "storage_attachments", None) or [])
    deletion_blockers = list(getattr(volume, "storage_deletion_blockers", None) or [])
    if stale:
        deletion_blockers.append("Docker ownership and attachment snapshot is stale or unavailable.")
    if volume.is_mounted_on_service():
        deletion_blockers.append("The volume is marked mounted by its owning service.")
    details.update({
        "id": str(volume.pk),
        "user_id": str(volume.user_id),
        "service_id": str(volume.service_id) if volume.service_id else None,
        "state": "attached" if volume.service_id else "released",
        "runtime_state": runtime_state,
        "requested_enforcement_mode": getattr(volume, "requested_enforcement_mode", REQUESTED_MONITORED_ONLY),
        "mounted": bool(volume.is_mounted_on_service()),
        "attachments": attachment_rows,
        "delete_eligible": not deletion_blockers,
        "deletion_blockers": deletion_blockers,
        "created_at": volume.created_at.isoformat() if volume.created_at else None,
        "updated_at": volume.updated_at.isoformat() if volume.updated_at else None,
        "measured_at": measured_at.isoformat() if measured_at else None,
        "snapshot_stale": stale,
    })
    return details


def refresh_volume_usage_snapshots(client=None) -> dict[str, Any]:
    """Refresh all registered volume usage with one daemon-wide df request."""
    from django.utils import timezone
    from services.models import Volume as RegistryVolume

    if client is None:
        from deployments.core.manager.client_manager import Client
        client = Client().client

    rows = list(RegistryVolume.objects.select_related("service").all())
    measured_at = timezone.now()
    try:
        docker_rows = list(client.volumes.list())
        docker_by_name = {
            str(getattr(item, "name", "") or (getattr(item, "attrs", {}) or {}).get("Name") or ""): item
            for item in docker_rows
        }
        df_rows = _records(client.df())
        usage_by_name = {_name(item): _used_bytes(item) for item in df_rows if _name(item)}
        registered_names = set()
        for row in rows:
            registered_names.add(row.get_docker_volume_name())
            if row.name:
                registered_names.add(str(row.name))
        containers = (
            list(client.containers.list(all=True, filters={"volume": sorted(registered_names)}))
            if registered_names else []
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:2000]
        for row in rows:
            row.storage_usage_state = "error"
            row.storage_usage_error = error
            row.storage_runtime_state = "unknown"
            row.save(update_fields=[
                "storage_usage_state", "storage_usage_error",
                "storage_runtime_state", "updated_at",
            ])
        return {"volumes": len(rows), "measured": 0, "errors": len(rows), "error": error}

    attachments_by_name: dict[str, list[dict[str, Any]]] = {}
    for container in containers:
        attrs = getattr(container, "attrs", {}) or {}
        labels = dict(getattr(container, "labels", {}) or attrs.get("Config", {}).get("Labels") or {})
        mounts = attrs.get("Mounts") or []
        for mount in mounts:
            if str(mount.get("Type") or "") != "volume":
                continue
            mount_name = str(mount.get("Name") or mount.get("Source") or "")
            if mount_name:
                attachments_by_name.setdefault(mount_name, []).append({
                    "id": str(getattr(container, "id", "") or attrs.get("Id") or ""),
                    "name": str(getattr(container, "name", "") or ""),
                    "state": str(getattr(container, "status", attrs.get("State", {}).get("Status", "unknown"))),
                    "service_id": labels.get("passdeployer.service") or labels.get("service.id"),
                })

    fresh = errors = 0
    for row in rows:
        canonical = row.get_docker_volume_name()
        stored = str(row.name or "")
        name = canonical if canonical in docker_by_name else stored if stored in docker_by_name else canonical
        raw = docker_by_name.get(name)
        row.storage_usage_error = ""
        row.storage_usage_measured_at = measured_at
        row.storage_attachments = attachments_by_name.get(name, [])
        blockers = []
        if raw is None:
            row.storage_runtime_state = "missing"
            row.storage_usage_state = "missing"
            row.storage_usage_bytes = None
            blockers.append("Docker volume is missing.")
            row.storage_driver = "unknown"
            row.storage_scope = "unknown"
        else:
            attrs = getattr(raw, "attrs", {}) or {}
            labels = dict(attrs.get("Labels") or {})
            row.storage_runtime_state = "present"
            row.storage_driver = str(attrs.get("Driver") or "unknown")
            row.storage_scope = str(attrs.get("Scope") or "unknown")
            identity_ok = (
                labels.get("managed-by") == "django-paas-deployer"
                and labels.get("passdeployer.volume") == str(row.pk)
                and labels.get("passdeployer.user") == str(row.user_id)
                and (not row.service_id or bool(labels.get("passdeployer.service")))
                and (
                    not getattr(row, "released_at", None)
                    or bool(labels.get("passdeployer.service") or labels.get("passdeployer.application"))
                )
            )
            if not identity_ok:
                row.storage_usage_state = "ownership_mismatch"
                row.storage_usage_bytes = None
                blockers.append("Docker ownership labels do not match the registry identity.")
            else:
                used = usage_by_name.get(name)
                row.storage_usage_bytes = used
                if used is None:
                    row.storage_usage_state = "unknown"
                    row.storage_usage_error = "Docker did not return a measurable size for this volume."
                else:
                    row.storage_usage_state = "fresh"
                    fresh += 1
            if row.storage_attachments:
                blockers.append("Docker containers are attached to this volume.")
        if row.is_mounted_on_service():
            blockers.append("The volume is marked mounted by its owning service.")
        row.storage_deletion_blockers = blockers
        if row.storage_usage_state not in {"fresh"}:
            errors += 1
        row.save(update_fields=[
            "storage_usage_bytes", "storage_usage_state", "storage_usage_measured_at",
            "storage_usage_error", "storage_runtime_state", "storage_driver",
            "storage_scope", "storage_attachments", "storage_deletion_blockers",
            "updated_at",
        ])
    return {"volumes": len(rows), "measured": fresh, "errors": errors, "df_calls": 1}


def reconcile_managed_volumes(client) -> dict[str, list[dict[str, Any]]]:
    """Compare Docker volumes on the connected node with the Django registry.

    The report distinguishes logical ownership from physical retention and
    exposes measured usage when Docker provides it.
    """
    try:
        docker_rows = client.volumes.list()
    except Exception as exc:
        return {
            "active_tenant_storage": [],
            "released_retained_storage": [],
            "orphan_storage": [],
            "unknown_storage": [],
            "docker_orphans": [],
            "docker_unowned_conflicts": [],
            "missing_docker": [],
            "error": [{"exception_type": type(exc).__name__, "error": str(exc)}],
        }

    docker_by_name = {}
    for row in docker_rows:
        attrs = getattr(row, "attrs", {}) or {}
        name = str(getattr(row, "name", "") or attrs.get("Name") or "").strip()
        if name:
            docker_by_name[name] = row

    try:
        from services.models import Volume as RegistryVolume
        registry_rows = list(
            RegistryVolume.objects.values(
                "id", "name", "service_id", "size_mb", "released_at"
            )
        )
    except Exception as exc:
        return {
            "active_tenant_storage": [],
            "released_retained_storage": [],
            "orphan_storage": [],
            "unknown_storage": [],
            "docker_orphans": [],
            "docker_unowned_conflicts": [],
            "missing_docker": [],
            "error": [{"exception_type": type(exc).__name__, "error": str(exc)}],
        }

    usage_by_name = {}
    try:
        for record in _records(client.df()):
            name = _name(record)
            if name:
                usage_by_name[name] = _used_bytes(record)
    except Exception:
        # Reconciliation remains useful even when Docker cannot report sizes.
        usage_by_name = {}

    expected = {}
    for row in registry_rows:
        volume_id = str(row["id"])
        expected_name = canonical_volume_name(volume_id, row["name"])
        expected[expected_name] = row

    managed_names = set()
    for name, row in docker_by_name.items():
        labels = dict((getattr(row, "attrs", {}) or {}).get("Labels") or {})
        if labels.get("managed-by") == "django-paas-deployer":
            managed_names.add(name)

    active_tenant_storage = []
    released_retained_storage = []
    for name, row in expected.items():
        if name not in docker_by_name:
            continue
        used_bytes = usage_by_name.get(name)
        item = {
            "volume": name,
            "service_id": str(row["service_id"]) if row["service_id"] else None,
            "declared_mb": row["size_mb"],
            "used_mb": round(used_bytes / (1024 * 1024), 2) if used_bytes is not None else None,
            "usage_available": used_bytes is not None,
            "scope": "connected_node",
        }
        if row["released_at"] is not None and not row["service_id"]:
            item.update({
                "classification": "released_retained_storage",
                "released_at": row["released_at"].isoformat(),
            })
            released_retained_storage.append(item)
        elif row["service_id"]:
            item["classification"] = "active_tenant_storage"
            active_tenant_storage.append(item)

    docker_orphans = [
        {
            "volume": name,
            "scope": "connected_node",
            "classification": "orphan_storage",
            "used_mb": (
                round(usage_by_name[name] / (1024 * 1024), 2)
                if usage_by_name.get(name) is not None else None
            ),
        }
        for name in sorted(managed_names - set(expected))
    ]
    unknown_storage = [
        {
            "volume": name,
            "scope": "connected_node",
            "classification": "unknown_storage",
            "used_mb": (
                round(usage_by_name[name] / (1024 * 1024), 2)
                if usage_by_name.get(name) is not None else None
            ),
        }
        for name in sorted(set(docker_by_name) - managed_names - set(expected))
    ]

    return {
        "active_tenant_storage": active_tenant_storage,
        "released_retained_storage": released_retained_storage,
        "orphan_storage": docker_orphans,
        "unknown_storage": unknown_storage,
        "docker_orphans": docker_orphans,
        "docker_unowned_conflicts": [
            {
                "volume": name,
                "scope": "connected_node",
                "expected_service_id": str(expected[name]["service_id"]) if expected[name]["service_id"] else None,
                "expected_declared_mb": expected[name]["size_mb"],
            }
            for name in sorted(set(expected) & set(docker_by_name) - managed_names)
        ],
        "missing_docker": [
            {
                "volume": name,
                "service_id": str(row["service_id"]) if row["service_id"] else None,
                "declared_mb": row["size_mb"],
                "scope": "connected_node",
            }
            for name, row in sorted(expected.items())
            if name not in docker_by_name
        ],
        "error": [],
    }
