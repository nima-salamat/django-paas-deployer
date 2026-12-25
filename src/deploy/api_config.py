"""Deploy API configuration helpers for platform routing and DB credentials."""

import json
import logging

from deploy.models import Deploy

logger = logging.getLogger(__name__)

def _parse_deploy_config(raw) -> dict:
    """Normalize Deploy.config whether stored as a dict or JSON string."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, str) and parsed.strip():
                parsed_twice = json.loads(parsed)
                if isinstance(parsed_twice, dict):
                    return parsed_twice
        except Exception:
            pass
    return {}


def _normalize_db_credentials(cfg: dict, platform: str) -> dict:
    """
    Ensure MySQL/MariaDB always have a non-empty root_password when possible,
    and surface a clear error shape for missing secrets.

    Returns a shallow-copied cfg.  Does NOT invent passwords — only aliases
    password → root_password when root_password is blank.
    """
    out = dict(cfg or {})
    p = str(platform or out.get("platform") or "").strip().lower()
    if p in ("mysql", "mariadb"):
        root = str(out.get("root_password") or "").strip()
        pw = str(out.get("password") or "").strip()
        if not root and pw:
            out["root_password"] = pw
        # Keep password for MYSQL_PASSWORD (app user) if username is set
        if not pw and root and str(out.get("username") or "").strip():
            out["password"] = root
    return out


def _db_credential_audit(cfg: dict) -> dict:
    """Non-secret audit of which credential keys are present (for logs)."""
    keys = ("root_password", "password", "username", "database", "port")
    present = {}
    for k in keys:
        v = cfg.get(k)
        if v is None:
            present[k] = False
        elif isinstance(v, str):
            present[k] = bool(v.strip())
        else:
            present[k] = bool(v)
    return present

def _resolve_platform(deploy) -> str:
    """
    Resolve platform for routing DB vs app deploy tasks.

    Order: deploy.config["platform"] → service.plan.platform → "docker".
    """
    # Tenant config is never authoritative for execution class. The Plan
    # selected by the service determines the platform family and resource
    # boundary. This prevents switching an APP plan into a DB/custom runtime.
    service = getattr(deploy, "service", None)
    plan = getattr(service, "plan", None) if service is not None else None
    if plan is not None and getattr(plan, "platform", None):
        return str(plan.platform).strip().lower()

    if service is not None and getattr(service, "plan_id", None):
        try:
            from plans.models import Plan
            plat = (
                Plan.objects.filter(pk=service.plan_id)
                .values_list("platform", flat=True)
                .first()
            )
            if plat:
                return str(plat).strip().lower()
        except Exception:
            logger.exception("Failed to resolve plan.platform for deploy %s", getattr(deploy, "pk", None))

    return "docker"


def _ensure_config_platform(deploy, platform: str) -> dict:
    """Persist platform onto deploy.config when missing so later starts stay correct."""
    cfg = _parse_deploy_config(getattr(deploy, "config", None))
    if cfg.get("platform") != platform:
        cfg["platform"] = platform
        Deploy.objects.filter(pk=deploy.pk).update(config=cfg)
    return cfg


