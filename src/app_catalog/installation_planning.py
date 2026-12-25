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

class InstalledApplicationPlan:
    instance: ApplicationInstance
    definition: object
    resolved: dict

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

def _resolve_service_plans(
    resolved: dict,
    *,
    base_plan: Plan | None = None,
    service_plan_ids: dict | None = None,

def resource_summary_for_resolved(
    resolved: dict,
    base_plan: Plan | None = None,
    *,
    service_plan_ids: dict | None = None,
    service_plans: dict[str, Plan] | None = None,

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

def validate_install_request(
    user,
    payload: dict,
    *,
    require_public: bool = False,

__all__ = [
    "ApplicationNameConflict",
    "InstalledApplicationPlan",
    "safe_slug",
    "_service_public_host",
    "prepare_application_resolution",
    "_resolve_service_plans",
    "resource_summary_for_resolved",
    "application_services_for_cleanup",
    "validate_install_request",
]
