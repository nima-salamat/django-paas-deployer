"""Framework-independent Dockerfile text transformations."""
from __future__ import annotations
import re
import shlex

_DEFAULT_NPM_REGISTRY = "https://registry.npmjs.org"

def _shell_quote(value: str) -> str:
    """Quote a generated CLI token without allowing shell interpretation."""
    import shlex
    return shlex.quote(str(value))

def _strip_cmd_entrypoint(dockerfile: str) -> str:
    cleaned = re.sub(r"^\s*(CMD|ENTRYPOINT)\s+.*$", "", dockerfile, flags=re.MULTILINE)
    return cleaned.rstrip()

def _replace_cmd(dockerfile: str, new_cmd: str) -> str:
    cleaned = _strip_cmd_entrypoint(dockerfile)
    parts = new_cmd.split()
    json_array = "[" + ", ".join(f'"{p}"' for p in parts) + "]"
    return cleaned + f"\n\nCMD {json_array}\n"

def _inject_npm_registry_into_dockerfile(
    dockerfile: str,
    *,
    package_manager: str = "npm",
    config=None,
) -> str:
    """
    Ensure the first package-manager install step uses the configured npm
    registry mirror (``MIRROR_NPM`` / SystemSetting ``mirror.npm``).

    Prepends ``npm|pnpm|yarn config set registry <mirror>`` to the first
    matching ``RUN … install`` line when the resolved registry differs from
    the public default. Safe to call multiple times (idempotent).
    """
    if "config set registry" in dockerfile:
        return dockerfile
    registry = _resolve_frontend_npm_registry(config)
    line = _registry_config_line(package_manager or "npm", registry)
    if not line:
        return dockerfile

    # Match common install RUN forms used by global Node/SPA templates and
    # the Laravel frontend injector.
    install_re = re.compile(
        r"^(RUN\s+)((?:corepack enable &&\s+)?"
        r"(?:npm ci(?:\s+--omit=dev)?|npm install(?:\s+--omit=dev)?|"
        r"pnpm install(?:\s+--frozen-lockfile)?|"
        r"yarn install(?:\s+--frozen-lockfile)?|"
        r"bun install)"
        r"[^\n]*)$",
        re.MULTILINE,
    )

    def _prepend(m: re.Match) -> str:
        return f"{m.group(1)}{line} && {m.group(2)}"

    new_df, n = install_re.subn(_prepend, dockerfile, count=1)
    return new_df if n else dockerfile


# ---------------------------------------------------------------------------
# Supervisor (web + celery worker [+ beat])
# ---------------------------------------------------------------------------

def _resolve_frontend_npm_registry(config) -> str:
    """Return the npm registry mirror to use for any npm/pnpm/yarn install.

    Resolution order (first non-empty wins):
      1. ``config.frontend.npm_registry``  (tenant override in Deploy.config)
      2. ``config.environment.MIRROR_NPM`` / ``NPM_REGISTRY``
      3. The global ``mirror.npm`` SystemSetting via ``core.settings_service``
      4. Code-level ``MIRROR_NPM`` constant in ``core.global_settings.config``
         (operator fills this; empty keeps the public default)

    The returned value is always a string. When it differs from the public
    default we emit a ``* config set registry`` line so installs work behind
    regional mirrors (cnpm, ir npm, …).
    """
    candidate = ""
    if config is not None:
        frontend = getattr(config, "frontend", None) or {}
        if isinstance(frontend, dict):
            candidate = (frontend.get("npm_registry") or frontend.get("registry") or "").strip()
        if not candidate:
            env = getattr(config, "environment", None) or {}
            if isinstance(env, dict):
                candidate = (env.get("MIRROR_NPM") or env.get("NPM_REGISTRY") or "").strip()
    if not candidate:
        try:
            from core import settings_service as svc
            candidate = (svc.mirror_npm() or "").strip()
        except Exception:
            candidate = ""
    if not candidate:
        # Code-level fallback from global_settings.config (operator-filled).
        try:
            from core.global_settings.config import MIRROR_NPM
            candidate = (MIRROR_NPM or "").strip()
        except Exception:
            candidate = ""
    # Fall back to the public default so the Dockerfile line is always valid.
    return candidate or _DEFAULT_NPM_REGISTRY

def _registry_config_line(package_manager: str, registry: str) -> str:
    """Return the shell snippet that points a package manager at ``registry``.

    Returns an empty string when ``registry`` is empty, when it equals the
    package manager's built-in public default (so we do not pollute the
    Dockerfile with redundant `config set` lines), or when the package
    manager has no `config set registry` command we can safely emit.
    """
    registry = (registry or "").strip()
    if not registry:
        return ""
    pm = (package_manager or "npm").strip().lower()
    builtin_defaults = {
        "npm": _DEFAULT_NPM_REGISTRY,
        "pnpm": _DEFAULT_NPM_REGISTRY,
        "yarn": _DEFAULT_NPM_REGISTRY,
    }
    if builtin_defaults.get(pm) == registry:
        return ""
    if pm == "npm":
        return f"npm config set registry {registry}"
    if pm == "pnpm":
        return f"pnpm config set registry {registry}"
    if pm == "yarn":
        # Yarn classic / berry both accept this form.
        return f"yarn config set registry {registry}"
    # bun does not currently expose a `config set registry`; users behind a
    # mirror can pass an explicit install_command if they need to.
    return ""

def _ensure_port_placeholder(dockerfile: str, port: int | None) -> str:
    """Replace residual ``{port}`` placeholders in the Dockerfile text."""
    if port is None:
        try:
            from core.global_settings.config import DEFAULT_EXPOSE_PORT
            port = DEFAULT_EXPOSE_PORT
        except Exception:
            port = 80
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 80
    return dockerfile.replace("{port}", str(port))

__all__ = ["_DEFAULT_NPM_REGISTRY", "_ensure_port_placeholder", "_inject_npm_registry_into_dockerfile", "_registry_config_line", "_replace_cmd", "_resolve_frontend_npm_registry", "_shell_quote", "_strip_cmd_entrypoint"]
