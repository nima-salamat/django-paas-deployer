"""Backward-compatible Ready App installation service imports.

Implementation lives in installation_planning.py and materializer.py. Keep
this module as the stable import path for callers that historically imported
catalog installation helpers from app_catalog.services.
"""
from .installation_planning import (
    ApplicationNameConflict,
    InstalledApplicationPlan,
    safe_slug,
    _service_public_host,
    prepare_application_resolution,
    _resolve_service_plans,
    resource_summary_for_resolved,
    application_services_for_cleanup,
)
from .materializer import (
    _display_catalog_component_name,
    _catalog_service_name,
    _render_volume_size,
    _find_plan,
    _render_service_value,
    _secret_references,
    _render_secret_value,
    _database_runtime_config,
    _write_archive,
    _dockerfile_healthcheck,
    validate_install_request,
    _create_application_installation,
    create_application_installation,
)

__all__ = [
    "ApplicationNameConflict",
    "InstalledApplicationPlan",
    "safe_slug",
    "_service_public_host",
    "prepare_application_resolution",
    "_resolve_service_plans",
    "resource_summary_for_resolved",
    "application_services_for_cleanup",
    "_display_catalog_component_name",
    "_catalog_service_name",
    "_render_volume_size",
    "_find_plan",
    "_render_service_value",
    "_secret_references",
    "_render_secret_value",
    "_database_runtime_config",
    "_write_archive",
    "_dockerfile_healthcheck",
    "validate_install_request",
    "_create_application_installation",
    "create_application_installation",
]
