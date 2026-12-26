"""Ready App installation resolution, validation and planning primitives."""
from __future__ import annotations

import copy
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import transaction, IntegrityError
from django.utils.text import slugify

from plans.models import Plan
from services.models import PrivateNetwork, Service, ServiceProcess, ServiceEnvironmentVariable, ServiceSecret, Volume, ServiceEndpoint
from deploy.models import Deploy
from deploy.naming import allocate_deploy_name
from core.global_settings.config import PlanTypeChoices, SERVICE_STATUS_CHOICES
from .catalog import ApplicationCatalog, CatalogValidationError, is_public_definition, resolve_variant
from .models import ApplicationInstance, ApplicationInstanceService, ApplicationStatus
from services.ports import sync_endpoint_reservation
from .plan import plan_from_resolved
import shlex


_NAME_RE = re.compile(r"[^a-z0-9-]+")


class ApplicationNameConflict(CatalogValidationError):
    """Raised when a user concurrently claims an existing application slug."""

    def __init__(self, message: str, existing_installation_id: str | None = None):
        super().__init__(message)
        self.existing_installation_id = existing_installation_id





@dataclass(frozen=True)
class InstalledApplicationPlan:
    instance: ApplicationInstance
    definition: object
    resolved: dict


_PLATFORM_PUBLIC_HOST_TOKEN = "__PASSDEPLOYER_PUBLIC_HOST__"


def safe_slug(value: str) -> str:
    s = slugify(value or "app")[:42].strip("-") or "app"
    return s

def _service_public_host(service: Service) -> str:
    """Return the canonical public host derived from the created Service id."""
    from services.serializers import _service_host

    host = str(_service_host(service) or "").strip().lower().rstrip(".")
    if not host:
        raise CatalogValidationError("The platform deployment domain is not configured.")
    return host

def prepare_application_resolution(definition, variant_id: str, name: str, config: dict | None = None, *, public: bool = False) -> dict:
    """Resolve an app from user inputs while applying platform-owned controls."""
    requested = dict(config or {})
    if len(str(name or "").strip()) > 50:
        raise CatalogValidationError("Application name must be 50 characters or fewer.")
    if public:
        variant = definition.variants.get(str(variant_id)) or {}
        domain_field = next(
            (field for field in (variant.get("fields") or []) if str(field.get("id")) == "domain"),
            None,
        )
        if domain_field is None:
            raise CatalogValidationError("Public Ready Apps must define a platform-managed domain field.")
        if domain_field.get("user_editable", True) is not False:
            raise CatalogValidationError("Public Ready App domain fields must be platform-managed.")
        supplied_domain = requested.get("domain")
        if supplied_domain not in (None, ""):
            raise CatalogValidationError("The public hostname is assigned automatically after the application is created.")
        # Resolve with an internal placeholder. The real hostname depends on
        # the id of the newly created public Service.
        requested["domain"] = _PLATFORM_PUBLIC_HOST_TOKEN
    resolved = resolve_variant(definition, str(variant_id), requested)
    resolved["config"]["slug"] = safe_slug(name)
    if public:
        resolved["config"]["domain"] = _PLATFORM_PUBLIC_HOST_TOKEN
        resolved["config"]["https"] = True
    return resolved

def _find_plan(*, base_plan: Plan, platform: str, plan_type: str) -> Plan:
    plan_type = str(plan_type or PlanTypeChoices.APP)
    platform = str(platform or "docker").lower().strip()
    if plan_type in {str(PlanTypeChoices.APP), str(PlanTypeChoices.READY)}:
        if str(base_plan.platform) != "docker" or str(base_plan.plan_type) not in {
            str(PlanTypeChoices.APP), str(PlanTypeChoices.READY)
        }:
            raise CatalogValidationError("Choose an application plan that supports Docker/ready-made applications.")
        return base_plan
    if plan_type == str(PlanTypeChoices.DB):
        if platform == "docker":
            raise CatalogValidationError("Database catalog services must declare a database platform.")
        db_plan = Plan.objects.filter(platform=platform, plan_type=PlanTypeChoices.DB).order_by("id").first()
        if db_plan is None:
            raise CatalogValidationError(f"No database plan is configured for catalog database platform {platform!r}.")
        return db_plan
    raise CatalogValidationError(f"Unsupported catalog plan type: {plan_type}")


def _display_catalog_component_name(value: str) -> str:
    text = str(value or "").replace("_", " ").replace("-", " ").strip()
    return text.title() or "Managed component"


def _render_volume_size(value, *, config: dict, secrets: dict) -> int:
    rendered = _render_service_value(str(value or 1024), config=config, secrets=secrets, service_hosts={})
    try:
        return max(1, int(rendered))
    except (TypeError, ValueError) as exc:
        raise CatalogValidationError(f"Invalid catalog volume size: {value!r}") from exc


def _resolve_service_plans(
    resolved: dict,
    *,
    base_plan: Plan | None = None,
    service_plan_ids: dict | None = None,
) -> dict[str, Plan]:
    """Resolve one server-validated resource Plan for each immutable child service."""
    application_plan = plan_from_resolved(resolved)
    selected = service_plan_ids or {}
    if not isinstance(selected, dict):
        raise CatalogValidationError("service_plan_ids must be an object keyed by service key.")

    service_keys = {str(spec.key) for spec in application_plan.services}
    selected_keys = {str(key) for key in selected}
    if selected and selected_keys != service_keys:
        missing = sorted(service_keys - selected_keys)
        extra = sorted(selected_keys - service_keys)
        details = []
        if missing:
            details.append("missing: " + ", ".join(missing))
        if extra:
            details.append("unknown: " + ", ".join(extra))
        raise CatalogValidationError(
            "Choose a resource plan for every application service (" + "; ".join(details) + ")."
        )
    if service_plan_ids is not None and any(
        selected.get(key) in (None, "") for key in service_keys
    ):
        raise CatalogValidationError("Choose a resource plan for every application service.")

    plans: dict[str, Plan] = {}
    for spec in application_plan.services:
        key = str(spec.key)
        selected_id = selected.get(key)
        if selected_id not in (None, ""):
            assigned = Plan.objects.filter(pk=selected_id).first()
            if assigned is None:
                raise CatalogValidationError(
                    f"Selected resource plan for service {key!r} was not found."
                )
            expected_platform = str(spec.platform or "docker").strip().lower()
            actual_platform = str(assigned.platform or "").strip().lower()
            expected_type = str(spec.plan_type or PlanTypeChoices.APP)
            allowed_types = (
                {str(PlanTypeChoices.APP), str(PlanTypeChoices.READY)}
                if expected_type in {str(PlanTypeChoices.APP), str(PlanTypeChoices.READY)}
                else {expected_type}
            )
            if actual_platform != expected_platform or str(assigned.plan_type) not in allowed_types:
                raise CatalogValidationError(
                    f"The selected plan for service {key!r} must match "
                    f"platform={expected_platform} and plan_type={expected_type}."
                )
        elif base_plan is not None:
            assigned = _find_plan(
                base_plan=base_plan,
                platform=spec.platform,
                plan_type=spec.plan_type,
            )
        else:
            expected_type = str(spec.plan_type or PlanTypeChoices.APP)
            allowed_types = (
                (PlanTypeChoices.APP, PlanTypeChoices.READY)
                if expected_type in {str(PlanTypeChoices.APP), str(PlanTypeChoices.READY)}
                else (expected_type,)
            )
            assigned = Plan.objects.filter(
                platform=str(spec.platform or "docker").lower(),
                plan_type__in=allowed_types,
            ).order_by("id").first()
            if assigned is None:
                raise CatalogValidationError(
                    f"No resource plan is available for service {key!r} "
                    f"({spec.platform}/{expected_type})."
                )
        plans[key] = assigned
    return plans

def resource_summary_for_resolved(
    resolved: dict,
    base_plan: Plan | None = None,
    *,
    service_plan_ids: dict | None = None,
    service_plans: dict[str, Plan] | None = None,
) -> dict:
    """Validate every child allocation and return a server-authoritative preview."""
    application_plan = plan_from_resolved(resolved)
    assigned_plans = service_plans or _resolve_service_plans(
        resolved,
        base_plan=base_plan,
        service_plan_ids=service_plan_ids,
    )
    services = []
    total_storage = 0
    total_cpu = 0.0
    total_ram = 0.0
    total_price = 0.0

    for spec in application_plan.services:
        assigned = assigned_plans[str(spec.key)]
        storage_mb = sum(
            _render_volume_size(volume.size_mb, config=resolved.get("config") or {}, secrets=resolved.get("secrets") or {})
            for volume in spec.volumes
        )
        limit_mb = int(float(assigned.max_storage or 0) * 1024)
        if storage_mb > limit_mb:
            raise CatalogValidationError(
                f"Service {spec.key!r} requires {storage_mb} MB of persistent storage, "
                f"but its selected plan allows {limit_mb} MB."
            )
        total_storage += storage_mb
        replicas = max(1, int(spec.replicas or 1))
        total_cpu += float(assigned.max_cpu or 0) * replicas
        total_ram += float(assigned.max_ram or 0) * replicas
        total_price += float(assigned.price_per_hour or 0) * replicas
        services.append({
            "key": str(spec.key),
            "name": _display_catalog_component_name(spec.key),
            "role": "database" if spec.role == "database" or spec.plan_type == str(PlanTypeChoices.DB) else "application",
            "platform": spec.platform,
            "replicas": int(spec.replicas or 1),
            "plan_id": str(assigned.pk),
            "plan": {
                "name": str(assigned.name),
                "plan_type": str(assigned.plan_type),
                "platform": str(assigned.platform),
                "storage_type": str(assigned.storage_type),
            },
            "cpu_vcpu": float(assigned.max_cpu or 0),
            "ram_mb": float(assigned.max_ram or 0),
            "storage_mb": storage_mb,
            "storage_limit_mb": limit_mb,
            "volume_count": len(spec.volumes),
        })

    return {
        "service_count": len(services),
        "volume_count": sum(item["volume_count"] for item in services),
        "storage_mb": total_storage,
        "cpu_vcpu": total_cpu,
        "ram_mb": total_ram,
        "hourly_price": total_price,
        "services": services,
        "allocation_kind": "plan_limits",
    }

def application_services_for_cleanup(instance: ApplicationInstance):
    """Return application-owned Services and any unexpected network attachments.

    Bindings are the primary ownership source. The network plus immutable
    catalog metadata provide a legacy recovery path for installations that were
    partially deleted before child bindings could be removed.
    """
    bindings = list(
        instance.services.select_related("service", "deploy").all()
    )
    bound_service_ids = {str(binding.service_id) for binding in bindings}
    expected_keys = {
        str(spec.get("key"))
        for spec in ((instance.definition_snapshot or {}).get("_application_orchestration", {}).get("services") or [])
        if spec.get("key")
    }

    if instance.network_id:
        candidates = list(
            Service.objects.filter(
                user_id=instance.user_id,
                network_id=instance.network_id,
            ).order_by("created_at", "pk")
        )
    else:
        candidates = list(
            Service.objects.filter(
                user_id=instance.user_id,
                pk__in=[binding.service_id for binding in bindings],
            ).order_by("created_at", "pk")
        )

    owned = []
    unexpected = []
    seen = set()
    for service in candidates:
        service_id = str(service.pk)
        source = dict(service.source_config or {})
        application_owner = str(
            source.get("application_instance")
            or source.get("application_id")
            or ""
        )
        service_key = str(source.get("service_key") or "")
        catalog_id = str(source.get("catalog_id") or "")
        legacy_catalog_match = (
            service.source_kind == Service.SourceKind.CATALOG
            and catalog_id == str(instance.catalog_id)
            and service_key in expected_keys
        )
        if (
            service_id in bound_service_ids
            or application_owner == str(instance.pk)
            or legacy_catalog_match
        ):
            if service_id not in seen:
                owned.append(service)
                seen.add(service_id)
        else:
            unexpected.append(service)

    # A binding is authoritative even if a legacy/manual record temporarily
    # lacks the network relationship expected from the installed graph.
    for binding in bindings:
        service = binding.service
        if str(service.pk) not in seen:
            owned.append(service)
            seen.add(str(service.pk))

    return bindings, owned, unexpected

__all__ = [
    "ApplicationNameConflict",
    "InstalledApplicationPlan",
    "safe_slug",
    "_service_public_host",
    "prepare_application_resolution",
    "_resolve_service_plans",
    "resource_summary_for_resolved",
    "application_services_for_cleanup",
]
