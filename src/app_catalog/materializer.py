"""Ready App child-service and resource materialization workflow."""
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



from .installation_planning import (
    ApplicationNameConflict,
    InstalledApplicationPlan,
    _resolve_service_plans,
    prepare_application_resolution,
    safe_slug,
    validate_install_request,
)

def _display_catalog_component_name(value: str) -> str:
    text = str(value or "").replace("_", " ").replace("-", " ").strip()
    return text.title() or "Managed component"

def _catalog_service_name(user, application_slug: str, service_key: str, platform: str) -> str:
    """Build a readable, application-owned service name with platform suffix.

    Examples:
      my-deploy + wordpress + docker -> my-deploy-wordpress-docker
      my-deploy + mariadb + mariadb -> my-deploy-mariadb-mariadb

    Service.name is globally unique and limited to 30 characters, so any
    generated ordinal is inserted before the platform suffix to keep the
    platform visible at the end.
    """
    app_part = safe_slug(application_slug)
    component_part = safe_slug(service_key)
    platform_part = safe_slug(platform or "docker")
    suffix = f"-{platform_part}"
    prefix = f"{app_part}-{component_part}".strip("-")
    max_prefix = max(1, 30 - len(suffix))
    prefix = prefix[:max_prefix].rstrip("-") or "app"
    candidate = f"{prefix}{suffix}"[:30].rstrip("-")

    ordinal = 2
    while Service.objects.filter(name=candidate).exists():
        marker = f"-{ordinal}"
        available = max(1, 30 - len(suffix) - len(marker))
        base = prefix[:available].rstrip("-") or "app"
        candidate = f"{base}{marker}{suffix}"[:30].rstrip("-")
        ordinal += 1
    return candidate

def _render_volume_size(value, *, config: dict, secrets: dict) -> int:
    rendered = _render_service_value(str(value or 1024), config=config, secrets=secrets, service_hosts={})
    try:
        return max(1, int(rendered))
    except (TypeError, ValueError) as exc:
        raise CatalogValidationError(f"Invalid catalog volume size: {value!r}") from exc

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

def _render_service_value(value: str, *, config: dict, secrets: dict, service_hosts: dict) -> str:
    if not isinstance(value, str):
        return value
    out = value
    for key, val in config.items():
        out = out.replace(f"${{config.{key}}}", str(val))
    for key, host in service_hosts.items():
        out = out.replace(f"${{service.{key}.host}}", str(host))

    # Public Ready Apps resolve their hostname only after the public Service
    # row has been created. Earlier resolution therefore leaves the platform
    # placeholder in rendered strings such as WP_HOME and SERVICE_URL_*.
    # Always replace that deferred value during the final service materialization
    # so application containers never receive the internal placeholder.
    public_host = config.get("domain")
    if public_host not in (None, "", _PLATFORM_PUBLIC_HOST_TOKEN):
        out = out.replace(_PLATFORM_PUBLIC_HOST_TOKEN, str(public_host))
    return out

def _secret_references(value) -> set[str]:
    if isinstance(value, dict):
        refs = set()
        for item in value.values():
            refs.update(_secret_references(item))
        return refs
    if isinstance(value, (list, tuple)):
        refs = set()
        for item in value:
            refs.update(_secret_references(item))
        return refs
    if isinstance(value, str):
        return set(_SECRET_REF_RE.findall(value))
    return set()

def _render_secret_value(value: str, *, config: dict, secrets: dict, service_hosts: dict) -> str:
    rendered = _render_service_value(value, config=config, secrets={}, service_hosts=service_hosts)
    for key in _secret_references(rendered):
        if key not in secrets:
            raise CatalogValidationError(f"Catalog references unknown secret {key!r}.")
        rendered = rendered.replace(f"${{secret.{key}}}", str(secrets[key]))
    return rendered

def _database_runtime_config(spec: dict, *, environment: dict) -> dict:
    if str(spec.get("role") or "") != "database" or str(spec.get("plan_type") or "") != str(PlanTypeChoices.DB):
        return {}
    platform = str(spec.get("platform") or "").lower()
    normalized = {str(k).upper(): v for k, v in environment.items()}
    username = spec.get("database_username")
    database = spec.get("database_name")
    password = spec.get("password")
    root_password = spec.get("root_password")

    # MySQL and MariaDB images accept both MYSQL_* and MARIADB_* variable
    # families. Ready App definitions historically use both spellings, so the
    # normalized DB contract must read from either family rather than relying
    # on the selected image's preferred prefix.
    if platform in {"mysql", "mariadb"}:
        prefixes = ("MYSQL", "MARIADB")
    else:
        prefix = {
            "postgresql": "POSTGRES",
            "postgres": "POSTGRES",
            "mongodb": "MONGO",
            "mongo": "MONGO",
            "oracle": "ORACLE",
        }.get(platform, "")
        prefixes = (prefix,) if prefix else ()

    for prefix in prefixes:
        username = username or normalized.get(f"{prefix}_USER") or normalized.get(f"{prefix}_USERNAME")
        database = database or normalized.get(f"{prefix}_DB") or normalized.get(f"{prefix}_DATABASE")
        password = password or normalized.get(f"{prefix}_PASSWORD")
        root_password = root_password or normalized.get(f"{prefix}_ROOT_PASSWORD")

    return {key: value for key, value in {
        "platform": platform, "username": username, "database": database,
        "password": password, "root_password": root_password,
    }.items() if value not in (None, "")}

def _write_archive(dockerfile: str, extra_files: dict[str, str] | None = None) -> ContentFile:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Dockerfile", dockerfile)
        for name, content in (extra_files or {}).items():
            zf.writestr(name, content)
    return ContentFile(buf.getvalue(), name="catalog-deployment.zip")

def _dockerfile_healthcheck(healthcheck: dict | None) -> str:
    if not healthcheck or healthcheck.get("disable"):
        return ""
    test = healthcheck.get("test")
    if not test:
        return ""
    def duration(value):
        if value in (None, ""):
            return None
        text = str(value).strip()
        if text[-1:] in {"s", "m", "h"}:
            return text
        return text + "s"
    opts = []
    for key in ("interval", "timeout", "start_period"):
        value = duration(healthcheck.get(key))
        if value:
            opts.append(f"--{key.replace('_', '-')}={value}")
    retries = healthcheck.get("retries")
    if retries not in (None, ""):
        opts.append(f"--retries={int(retries)}")
    if isinstance(test, list):
        parts = [str(x) for x in test]
        mode = parts[0] if parts else "CMD-SHELL"
        args = parts[1:]
        if mode == "CMD-SHELL":
            # Compose's CMD-SHELL healthcheck maps to Dockerfile's shell-form
            # HEALTHCHECK, whose Dockerfile keyword is CMD. The Dockerfile
            # parser converts this shell form to an internal CMD-SHELL test;
            # emitting CMD-SHELL literally is invalid Dockerfile syntax.
            command = " ".join(args).strip()
            if not command:
                raise CatalogValidationError("Catalog healthcheck CMD-SHELL requires a command.")
            return "HEALTHCHECK " + " ".join(opts) + " CMD " + command
        if mode == "CMD":
            import json
            return "HEALTHCHECK " + " ".join(opts) + " CMD " + json.dumps(args)
        if mode == "NONE":
            return "HEALTHCHECK NONE"
    if isinstance(test, str):
        command = test.strip()
        if not command:
            raise CatalogValidationError("Catalog healthcheck command cannot be empty.")
        return "HEALTHCHECK " + " ".join(opts) + " CMD " + command
    raise CatalogValidationError("Unsupported catalog healthcheck test format.")

def _create_application_installation(
    user,
    payload: dict,
    storage_artifacts: list[tuple[object, str]],
    *,
    require_public: bool = False,

def create_application_installation(
    user,
    payload: dict,
    *,
    require_public: bool = False,

__all__ = [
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
    "_create_application_installation",
    "create_application_installation",
]
