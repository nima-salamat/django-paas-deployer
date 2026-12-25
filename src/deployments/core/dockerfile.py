from __future__ import annotations

import base64
import json
import logging
import re
import shlex
from urllib.parse import urlsplit

from .entrypoints import (
    check_package_json,
    check_requirements_txt,
    resolve_django_entrypoint,
    resolve_flask_entrypoint,
    resolve_fastapi_entrypoint,
    resolve_python_runtime_context,
    resolve_node_entrypoint,
)
from .exceptions import DeploymentValidationError
from .types import DeploymentConfig
from .project_model import (
    detect_archive_wrapper,
    frontend_info_from_model,
    strip_archive_prefix,
)

from core.global_settings.config import MIRROR_DOCKER

_module_logger = logging.getLogger(__name__)

# Security: validate user-supplied celery_app + entry_point overrides
# before they reach supervisord command= lines (which are parsed by sh).
from deployments.common.security import (
    validate_celery_app,
    validate_shell_command,
)


# ---------------------------------------------------------------------------
# Web commands
# ---------------------------------------------------------------------------


"
            "    && pipenv install --deploy --system\n"
        )
    else:
        lock = "COPY poetry.lock /app/\n" if any(n == "poetry.lock" or n.endswith("/poetry.lock") for n in _archive_names(tar_stream)) else ""
        if "poetry" in (install_cmd or "").lower() or lock:
            block = (
                "\n# --- Poetry dependency install ---\n"
                "WORKDIR /app\n"
                "COPY pyproject.toml /app/\n" + lock +
                "RUN pip install --no-cache-dir poetry \
"
                "    && poetry config virtualenvs.create false \
"
                "    && poetry install --only main --no-interaction --no-ansi\n"
            )
        else:
            block = (
                "\n# --- PEP 517 dependency install ---\n"
                "WORKDIR /app\n"
                "COPY pyproject.toml /app/\n"
            )
            non_poetry_install = True

    m=re.search(r"^COPY\s+\.\s+/app/?\s*$", dockerfile, flags=re.MULTILINE)
    if m:
        dockerfile=dockerfile[:m.start()]+block.rstrip()+"\n"+dockerfile[m.start():]
        if 'non_poetry_install' in locals():
            insert_at = m.start() + len(block.rstrip()) + 1 + len("COPY . /app")
            # Avoid relying on the exact source COPY spelling by inserting after the first matched COPY line.
            source_end = dockerfile.find("\n", m.start() + len(block.rstrip()) + 1)
            if source_end != -1:
                dockerfile = dockerfile[:source_end+1] + "RUN pip install --no-cache-dir .\n" + dockerfile[source_end+1:]
    else:
        dockerfile=dockerfile.rstrip()+"\n"+block
        if 'non_poetry_install' in locals():
            dockerfile += "RUN pip install --no-cache-dir .\n"
    return dockerfile


"run_schema_sql() {",
        f'  SCHEMA_FILES="{schema_list}"',
        '  if [ -z "$SCHEMA_FILES" ]; then return 0; fi',
        '  if [ -z "$DB_HOST" ] || [ -z "$DB_NAME" ]; then',
        '    echo "[entrypoint] Skipping schema import (DB_HOST/DB_DATABASE not set)."',
        "    return 0",
        "  fi",
        '  MARKER="/tmp/.paas_schema_imported"',
        '  if [ -f "$MARKER" ]; then',
        '    echo "[entrypoint] Schema already imported; skipping."',
        "    return 0",
        "  fi",
        '  echo "[entrypoint] Importing SQL schema files..."',
        "  for f in $SCHEMA_FILES; do",
        '    path=""',
        '    if [ -f "$APP_ROOT/$f" ]; then path="$APP_ROOT/$f"',
        '    elif [ -f "/var/www/html/$f" ]; then path="/var/www/html/$f"; fi',
        '    if [ -z "$path" ]; then echo "[entrypoint] ERROR: Schema not found: $f" >&2; return 1; fi',
        '    echo "[entrypoint] Importing $path ..."',
        "    php -r '",
        '      $h=getenv("DB_HOST")?:getenv("MYSQL_HOST");',
        '      $p=(int)(getenv("DB_PORT")?:getenv("MYSQL_PORT")?:3306);',
        '      $u=getenv("DB_USERNAME")?:getenv("DB_USER")?:getenv("MYSQL_USER")?:"root";',
        '      $w=getenv("DB_PASSWORD")?:getenv("MYSQL_PASSWORD")?:getenv("MYSQL_ROOT_PASSWORD")?:"";',
        '      $d=getenv("DB_DATABASE")?:getenv("MYSQL_DATABASE");',
        "      $file=$argv[1];",
        "      $m=new mysqli($h,$u,$w,$d,$p);",
        '      if($m->connect_errno){fwrite(STDERR,$m->connect_error);exit(1);}',
        '      $sql=file_get_contents($file);',
        '      if($sql===false){fwrite(STDERR,"cannot read");exit(1);}',
        "      if($m->multi_query($sql)){do{if($r=$m->store_result()){$r->free();}}while($m->more_results()&&$m->next_result());}",
        '      if($m->errno){fwrite(STDERR,$m->error);exit(1);}',
        "      $m->close(); echo \"OK\\n\";",
        "    ' \"$path\" || { echo \"[entrypoint] ERROR: failed to import $path\" >&2; return 1; }",
        "  done",
        '  touch "$MARKER" 2>/dev/null || true',
        '  echo "[entrypoint] Schema import finished."',
        "}",
        "",
        "ensure_composer_vendor",
        "bootstrap_laravel",
        "wait_for_db",
    ]

    if is_laravel:
        lines.append("run_laravel_migrate")
    else:
        lines.append("run_schema_sql")

    lines.extend(
        [
            'echo "[entrypoint] Starting Apache..."',
            "exec apache2-foreground",
            "",
        ]
    )
    return "\n".join(lines)


def _normalize_dockerfile_healthcheck_syntax(dockerfile: str) -> str:
    """Normalize Compose CMD-SHELL healthchecks into valid Dockerfile syntax.

    Compose represents shell healthchecks as ``["CMD-SHELL", command]``.
    Dockerfile has no ``CMD-SHELL`` instruction token; its shell-form
    HEALTHCHECK uses the ``CMD`` keyword and Docker internally records the
    resulting test as CMD-SHELL. This compatibility pass also repairs older
    catalog archives that were generated before this distinction was fixed.
    """
    lines = dockerfile.splitlines(keepends=True)
    normalized = []
    pattern = re.compile(
        r"^(?P<prefix>\s*HEALTHCHECK(?:\s+--[^\s]+(?:=[^\s]+)?)*)\s+"
        r"CMD-SHELL\s+(?P<command>.+?)(?P<newline>\r?\n)?$",
        flags=re.IGNORECASE,
    )
    for line in lines:
        match = pattern.match(line)
        if match:
            newline = match.group("newline") or ""
            line = (
                f"{match.group('prefix')} CMD {match.group('command')}"
                f"{newline}"
            )
        normalized.append(line)
    return "".join(normalized)


def _resolve_docker_registry_mirror() -> str:
    """Resolve the operator-configured Docker registry mirror, if any."""
    candidate = ""
    try:
        from core import settings_service as settings_service_module

        candidate = str(settings_service_module.mirror_docker() or "").strip()
    except Exception:
        candidate = ""

    if not candidate:
        candidate = str(MIRROR_DOCKER or "").strip()

    candidate = re.sub(r"^https?://", "", candidate, flags=re.IGNORECASE).rstrip("/")
    if candidate.lower() in {
        "",
        "docker.io",
        "index.docker.io",
        "registry-1.docker.io",
    }:
        return ""

    # The setting is a registry host (optionally with a port), not an image
    # reference or arbitrary URL. Reject malformed values rather than emit an
    # invalid FROM instruction or silently change build semantics.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?", candidate):
        return ""
    return candidate


def _rewrite_dockerhub_from_references(
    dockerfile: str,
    mirror: str,
) -> tuple[str, list[str]]:
    """Route unqualified Docker Hub FROM references through an operator mirror.

    Explicit registries (for example ghcr.io, a private host, or a host with a
    port), scratch stages, and variable-based FROM references are preserved.
    """
    mirror = str(mirror or "").strip().rstrip("/")
    if not mirror or not dockerfile:
        return dockerfile, []

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?", mirror):
        return dockerfile, []

    from_line = re.compile(
        r"^(?P<prefix>\s*FROM\s+(?:--platform=\S+\s+)?)"
        r"(?P<image>\S+)(?P<suffix>[ \t]*(?:AS[ \t]+\S+)?[ \t]*(?:#.*)?)$",
        flags=re.IGNORECASE,
    )
    rewritten: list[str] = []
    output: list[str] = []

    for line in dockerfile.splitlines(keepends=True):
        ending = ""
        body = line
        if body.endswith("\r\n"):
            body, ending = body[:-2], "\r\n"
        elif body.endswith("\n"):
            body, ending = body[:-1], "\n"

        match = from_line.match(body)
        if not match:
            output.append(line)
            continue

        image = match.group("image")
        if image.lower() == "scratch" or image.startswith("$"):
            output.append(line)
            continue

        first_component = image.split("/", 1)[0]
        # A dot or colon identifies an explicit registry only when it is the
        # first component of a multi-component reference. For official
        # shorthand such as wordpress:tag, the colon is the image tag.
        if "/" in image and (
            "." in first_component
            or ":" in first_component
            or first_component.lower() == "localhost"
        ):
            output.append(line)
            continue

        rewritten.append(image)
        output.append(
            f"{match.group('prefix')}{mirror}/{image}{match.group('suffix')}{ending}"
        )

    return "".join(output), rewritten


_PYTHON_BUILD_PLATFORMS = {"django", "flask", "python", "fastapi"}


def _resolve_operator_apt_mirror() -> str:
    """Resolve the current Wagtail APT mirror for managed Python builds."""
    try:
        from core import settings_service

        mirror = str(settings_service.mirror_apt() or "").strip()
    except Exception as exc:
        _module_logger.warning(
            "Could not resolve the operator APT mirror; using public Debian (%s).",
            type(exc).__name__,
        )
        mirror = ""
    if not mirror:
        return "http://deb.debian.org/debian/"
    parsed = urlsplit(mirror)
    if (
        any(char in mirror for char in ("\r", "\n", "\x00", "\"", "'"))
        or parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
    ):
        raise DeploymentValidationError(
            "The configured APT mirror must be an absolute HTTP(S) URL.",
            stage="dockerfile_generation",
            details={"setting": "CoreSettings.mirror_apt"},
        )
    return mirror.rstrip("/") + "/"


def _apply_operator_apt_mirror(dockerfile: str, mirror: str) -> str:
    """Replace stale public Debian source URLs in managed Python Dockerfiles."""
    mirror = str(mirror or "").strip()
    if not mirror:
        return dockerfile
    mirror = mirror.rstrip("/") + "/"
    source_url = re.compile(
        r"(?P<prefix>\bdeb\s+|^\s*URIs:\s*)"
        r"(?P<url>https?://[^\s'\";]+)",
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return source_url.sub(
        lambda match: f"{match.group('prefix')}{mirror}",
        dockerfile,
    )


def _resolve_operator_python_mirror() -> str:
    """Resolve the current operator PyPI mirror from Wagtail CoreSettings."""
    try:
        from core import settings_service

        mirror = str(settings_service.mirror_python() or "").strip()
    except Exception as exc:
        _module_logger.warning(
            "Could not resolve the operator PyPI mirror; using public PyPI (%s).",
            type(exc).__name__,
        )
        mirror = ""
    return mirror or "https://pypi.org/simple"


def _apply_operator_python_mirror(dockerfile: str, mirror: str) -> str:
    """Apply the live operator PyPI mirror to every stage of a managed build.

    Catalog snapshots can contain a mirror URL rendered at an earlier date.
    Refresh configured pip index options while preserving explicit public
    PyPI fallback commands, and set PIP_INDEX_URL for injected pip commands.
    """
    mirror = str(mirror or "").strip()
    parsed = urlsplit(mirror)
    if (
        any(char in mirror for char in ("\r", "\n", "\x00"))
        or parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
    ):
        raise DeploymentValidationError(
            "The configured PyPI mirror must be an absolute HTTP(S) URL.",
            stage="dockerfile_generation",
            details={"setting": "CoreSettings.mirror_python"},
        )

    shell_mirror = shlex.quote(mirror)
    index_option = re.compile(
        r"(?P<option>--index-url|-i)(?P<separator>\s+|=)"
        r"(?P<value>'[^']*'|\"[^\"]*\"|https?://[^\s\\]+)",
        flags=re.IGNORECASE,
    )

    def _replace_index(match: re.Match) -> str:
        # Keep an explicit public-index retry after the configured mirror
        # fails. Its preceding echo line is emitted by the platform templates.
        start = match.start()
        line_start = dockerfile.rfind("\n", 0, start)
        previous_line_start = (
            dockerfile.rfind("\n", 0, line_start) + 1 if line_start >= 0 else 0
        )
        previous_line = dockerfile[previous_line_start:line_start] if line_start >= 0 else ""
        if (
            "retrying" in previous_line.lower()
            and "https://pypi.org/simple" in previous_line.lower()
        ):
            return match.group(0)
        return f"{match.group('option')}{match.group('separator')}{shell_mirror}"

    dockerfile = index_option.sub(_replace_index, dockerfile)
    trusted_host_expression = re.compile(
        r"(?P<prefix>--trusted-host\s+\$\(echo\s+)"
        r"(?P<url>https?://[^\s|)]+)"
        r"(?P<suffix>\s*\|\s*sed\s+-E\s+'[^']+'\))",
        flags=re.IGNORECASE,
    )
    dockerfile = trusted_host_expression.sub(
        lambda match: (
            f"{match.group('prefix')}{shell_mirror}{match.group('suffix')}"
        ),
        dockerfile,
    )
    dockerfile = dockerfile.replace("{MIRROR_PYTHON}", shell_mirror)

    env_line = f"ENV PIP_INDEX_URL={json.dumps(mirror)}"
    output: list[str] = []
    stage_count = 0
    for line in dockerfile.splitlines():
        if re.match(r"^\s*ENV\s+PIP_INDEX_URL(?:=|\s)", line, flags=re.IGNORECASE):
            continue
        output.append(line)
        if re.match(r"^\s*FROM\s+", line, flags=re.IGNORECASE):
            output.append(env_line)
            stage_count += 1

    if stage_count == 0:
        output.insert(0, env_line)
    rendered = "\n".join(output)
    if dockerfile.endswith("\n"):
        rendered += "\n"
    return rendered


class DockerfileGenerator:
    def render(
        self,
        *,
        platform: str,
        dockerfile_template: str,
        tar_stream,
        config: DeploymentConfig | None = None,
        logger=None,
    ) -> str:
        if not dockerfile_template:
            raise DeploymentValidationError(
                "Dockerfile template is required.",
                stage="dockerfile_generation",
            )
        check_requirements_txt(tar_stream, platform=platform)
        check_package_json(tar_stream, platform=platform)
        platform = (platform or "").lower().strip()

        from .dockerfile_strategies import DockerfileRenderContext, strategy_for_platform

        strategy = strategy_for_platform(platform)
        rendered = strategy.render(
            DockerfileRenderContext(
                platform=platform,
                template=dockerfile_template,
                archive=tar_stream,
                config=config,
                logger=logger,
            )
        )

        # Final pass: resolve any leftover {port} from Config templates.
        port = None
        if config is not None and getattr(config, "port", None) is not None:
            port = config.port
        rendered = _ensure_port_placeholder(rendered, port)
        rendered = _normalize_dockerfile_healthcheck_syntax(rendered)
        rendered = _apply_resolved_base_images(rendered, config)

        runtime_options = (
            dict(getattr(config, "runtime_options", None) or {})
            if config is not None
            else {}
        )
        python_package_build = (
            platform in _PYTHON_BUILD_PLATFORMS
            or bool(
                re.search(
                    r"\b(?:pip3?|pipenv|poetry|uv)\s+(?:install|sync)\b",
                    rendered,
                    flags=re.IGNORECASE,
                )
            )
        )
        if (
            python_package_build
            and (
                runtime_options.get("operator_generated_dockerfile")
                or runtime_options.get("catalog_managed")
            )
        ):
            python_mirror = _resolve_operator_python_mirror()
            apt_mirror = _resolve_operator_apt_mirror()
            rendered = _apply_operator_python_mirror(rendered, python_mirror)
            rendered = _apply_operator_apt_mirror(rendered, apt_mirror)
            mirror_host = urlsplit(python_mirror).hostname or "unknown"
            apt_mirror_host = urlsplit(apt_mirror).hostname or "unknown"
            stage_count = len(
                re.findall(r"^\s*FROM\s+", rendered, flags=re.MULTILINE | re.IGNORECASE)
            )
            if logger is not None:
                logger.info(
                    "dockerfile_generation",
                    "Applied the current operator APT and PyPI mirrors to the managed Python build.",
                    progress=16,
                    details={
                        "python_mirror_host": mirror_host,
                        "python_mirror_source": "operator_settings",
                        "apt_mirror_host": apt_mirror_host,
                        "apt_mirror_source": "operator_settings",
                        "python_build_stages": stage_count,
                    },
                )
            else:
                _module_logger.info(
                    "Applied operator package mirrors apt_host=%s pypi_host=%s to managed build (%d stage(s)).",
                    apt_mirror_host,
                    mirror_host,
                    stage_count,
                )
        if runtime_options.get("catalog_managed"):
            registry_mirror = _resolve_docker_registry_mirror()
            rendered, mirrored_from_images = _rewrite_dockerhub_from_references(
                rendered,
                registry_mirror,
            )
            if mirrored_from_images and logger is not None:
                logger.info(
                    "dockerfile_generation",
                    "Catalog Docker Hub base images routed through the configured registry mirror.",
                    progress=15,
                    details={
                        "registry_mirror": registry_mirror,
                        "rewritten_base_images": mirrored_from_images,
                    },
                )
        resolved_base_images = dict(getattr(config, "base_images", {}) or {}) if config is not None else {}
        if platform in _PYTHON_BUILD_PLATFORMS or resolved_base_images:
            final_from_stages = [
                line.strip()
                for line in rendered.splitlines()
                if re.match(r"^\s*FROM\s+", line, flags=re.IGNORECASE)
            ]
            _module_logger.info(
                "Final Dockerfile base-image resolution platform=%s resolved_bases=%s from_stages=%s",
                platform,
                resolved_base_images or {},
                final_from_stages,
            )

        unresolved = re.findall(r"__[^\s]+__", rendered)
        if unresolved:
            raise DeploymentValidationError(
                "Dockerfile contains unresolved deployer placeholders.",
                stage="dockerfile_generation",
                details={"placeholders": sorted(set(unresolved))},
            )
        return rendered



# Compatibility re-exports for the pre-existing DockerfileGenerator imports.
from .dockerfile_renderers.common import (
    _DEFAULT_NPM_REGISTRY, _ensure_port_placeholder,
    _inject_npm_registry_into_dockerfile, _registry_config_line,
    _replace_cmd, _resolve_frontend_npm_registry, _shell_quote,
    _strip_cmd_entrypoint,
)
from .dockerfile_renderers.generic import _render_generic
from .dockerfile_renderers.node import (
    _apply_spa_port, _default_node_install_command, _default_spa_build_dir,
    _detect_build_dir_from_tar, _detect_node_package_manager_from_tar,
    _fix_spa_copy_paths, _is_nginx_compatible_cmd, _is_nginx_spa_template,
    _prepare_node_package_manager, _render_node_family, _resolve_spa_build_dir,
    _resolve_spa_port, _swap_npm_install,
)
from .dockerfile_renderers.php import (
    _DESTRUCTIVE_HOIST_RE, _PHP_EXT_PACKAGE_MAP, _apply_php_document_root,
    _apply_resolved_base_images, _composer_info, _detect_laravel_frontend,
    _detect_php_document_root, _detect_php_project, _inject_laravel_frontend_build,
    _inject_php_extensions, _inject_php_runtime, _php_app_root,
    _php_app_root_from_document_root, _php_entrypoint_script, _php_member_names,
    _php_min_version, _render_php, _resolve_composer_mirror,
    _resolve_php_image_version, _strip_base_owned_php_runtime,
    _strip_destructive_hoist, _strip_laravel_template_bootstrap,
)
from .dockerfile_renderers.python import (
    _SUPERVISOR_CONF_TEMPLATE, _SUPERVISOR_BEAT_SECTION, _align_entry_point_workers,
    _build_supervisor_addon, _celery_app_name, _celery_override_from_config,
    _django_web_command, _fastapi_uvicorn_command, _flask_web_command,
    _inject_pip_install, _prepare_python_dependency_install,
    _python_dependency_manifest, _python_import_path_from_archive,
    _render_django, _render_flask_or_python, _runtime_pip_packages,
    _worker_count_from_config,
)
