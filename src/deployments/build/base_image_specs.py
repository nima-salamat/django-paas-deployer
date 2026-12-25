"""Operator-owned base runtime image specifications and stable identities."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import socket
from dataclasses import dataclass
from typing import Any

from deployments.common.docker_identity import canonical_image_ref, canonical_image_tag
from deployments.core.manager.client_manager import get_docker_client

logger = logging.getLogger(__name__)

_PUBLIC_DEFAULT_DOCKER = "docker.io"

def _docker_mirror() -> str:
    try:
        from core.settings_service import mirror_docker
        value = str(mirror_docker() or "").strip().rstrip("/")
        if value:
            return value
    except Exception:
        pass
    try:
        from core.global_settings.config import MIRROR_DOCKER
        value = str(MIRROR_DOCKER or _PUBLIC_DEFAULT_DOCKER).strip().rstrip("/")
        return value or _PUBLIC_DEFAULT_DOCKER
    except Exception:
        return _PUBLIC_DEFAULT_DOCKER

def _host_key() -> str:
    explicit = os.environ.get("DEPLOY_DOCKER_HOST_ID")
    if explicit:
        return explicit
    try:
        client = get_docker_client()
        info = client.info() or {}
        daemon_id = info.get("ID") or info.get("SystemID") or info.get("Name")
        if daemon_id:
            return str(daemon_id)[:255]
    except Exception:
        pass
    return socket.gethostname()

def _normalize_version(value: Any, default: str) -> str:
    raw = str(value or default).strip().lstrip("vV")
    m = re.search(r"(\d+(?:\.\d+){0,2})", raw)
    if not m:
        return default
    parts = m.group(1).split(".")
    return ".".join(parts[:2]) if len(parts) > 1 else parts[0]

def _tag_token(value: str) -> str:
    # Base-image versions have already been normalized; the central identity
    # policy owns the final Docker tag validation without adding prefixes.
    return canonical_image_tag(value, default="default")

@dataclass(frozen=True)

class BaseImageSpec:
    logical_runtime: str
    version: str
    variant: str
    source_image: str
    repository: str
    tag: str
    dockerfile: str

    @property

    def image_ref(self) -> str:
        return canonical_image_ref(self.repository, self.tag)

def _spec_fingerprint(spec: BaseImageSpec) -> str:
    payload = "\n".join([
        "base-image-definition-v1",
        spec.logical_runtime,
        spec.version,
        spec.variant,
        spec.source_image,
        spec.repository,
        spec.tag,
        spec.dockerfile,
    ]).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

def _dockerfile_with_fingerprint(spec: BaseImageSpec, fingerprint: str) -> str:
    """Add an inspectable content fingerprint without making it part of itself."""
    match = re.search(r"^FROM[^\n]*$", spec.dockerfile, flags=re.IGNORECASE | re.MULTILINE)
    if not match:
        raise ValueError(f"Base image Dockerfile has no FROM instruction: {spec.image_ref}")
    label = (
        f'\nLABEL io.passdeployer.base-definition="{fingerprint}"'
        f' io.passdeployer.base-runtime="{spec.logical_runtime}:{spec.version}:{spec.variant}"'
    )
    return spec.dockerfile[:match.end()] + label + spec.dockerfile[match.end():]

def _legacy_php(version: str, *, public_root: bool) -> BaseImageSpec:
    """Reconstruct an old PHP definition only for in-flight legacy rows."""
    src = f"{_docker_mirror()}/php:{version}-apache"
    variant = "apache-public" if public_root else "apache-root"
    repository = "paas-base/php-apache" if public_root else "paas-base/php-apache-root"
    doc_root = "/var/www/html/public" if public_root else "/var/www/html"
    return BaseImageSpec(
        "php", version, variant, src, repository, f"{_tag_token(version)}-r1",
        f'''FROM {src}

ENV APACHE_DOCUMENT_ROOT={doc_root}\
    COMPOSER_ALLOW_SUPERUSER=1\
    COMPOSER_MEMORY_LIMIT=-1

WORKDIR /var/www/html

RUN apt-get update && apt-get install -y --no-install-recommends \
        git unzip libzip-dev libpng-dev libjpeg62-turbo-dev libfreetype6-dev \
        libicu-dev libonig-dev libxml2-dev curl ca-certificates \
    && docker-php-ext-configure gd --with-freetype --with-jpeg \
    && missing=""; for ext in mysqli pdo pdo_mysql opcache zip gd intl bcmath mbstring exif pcntl; do \
         if php -m | grep -Eiq "^${{ext}}$"; then \
             echo "PHP extension ${{ext}} already enabled; skipping build"; \
         else missing="$missing $ext"; fi; \
       done; \
       if [ -n "$missing" ]; then docker-php-ext-install -j$(nproc) $missing; fi \
    && a2enmod rewrite headers mime dir expires alias \
    && sed -i 's/AllowOverride None/AllowOverride All/g' /etc/apache2/apache2.conf \
    && printf '%s\\n' 'ServerName localhost' > /etc/apache2/conf-available/deployer-server-name.conf \
    && a2enconf deployer-server-name \
    && printf '%s\\n' '<VirtualHost *:80>' '    ServerName localhost' '    DocumentRoot {doc_root}' '    <Directory {doc_root}>' '        AllowOverride All' '        Require all granted' '        Options FollowSymLinks' '    </Directory>' '    RewriteEngine On' '    RewriteCond %{{REQUEST_FILENAME}} -f [OR]' '    RewriteCond %{{REQUEST_FILENAME}} -d' '    RewriteRule ^ - [END]' '    RewriteCond %{{REQUEST_FILENAME}} !-f' '    RewriteCond %{{REQUEST_FILENAME}} !-d' '    RewriteRule ^ index.php [L]' '</VirtualHost>' > /etc/apache2/sites-available/000-default.conf \
    && echo 'opcache.enable=1' >> /usr/local/etc/php/conf.d/opcache-laravel.ini \
    && rm -rf /var/lib/apt/lists/*

COPY --from={_docker_mirror()}/composer:2 /usr/bin/composer /usr/bin/composer

CMD ["apache2-foreground"]
'''
    )

def _php(version: str) -> BaseImageSpec:
    """Return the canonical generic PHP/Apache runtime base.

    DocumentRoot is application-specific and is applied later by
    ``DockerfileGenerator``. Therefore PHP has exactly one base identity:
    variant=apache, repository=paas-base/php-apache.
    """
    src = f"{_docker_mirror()}/php:{version}-apache"
    repository = "paas-base/php-apache"
    return BaseImageSpec(
        "php",
        version,
        "apache",
        src,
        repository,
        f"{_tag_token(version)}-r1",
        f'''FROM {src}

ENV COMPOSER_ALLOW_SUPERUSER=1 \
    COMPOSER_MEMORY_LIMIT=-1

WORKDIR /var/www/html

RUN apt-get update && apt-get install -y --no-install-recommends \
        git unzip libzip-dev libpng-dev libjpeg62-turbo-dev libfreetype6-dev \
        libicu-dev libonig-dev libxml2-dev curl ca-certificates \
    && docker-php-ext-configure gd --with-freetype --with-jpeg \
    && missing=""; for ext in mysqli pdo pdo_mysql opcache zip gd intl bcmath mbstring exif pcntl; do \
         if php -m | grep -Eiq "^${{ext}}$"; then \
             echo "PHP extension ${{ext}} already enabled; skipping build"; \
         else \
             missing="$missing $ext"; \
         fi; \
       done; \
       if [ -n "$missing" ]; then \
         echo "Installing missing PHP extensions:$missing"; \
         docker-php-ext-install -j$(nproc) $missing; \
       else \
         echo "All requested PHP extensions already enabled; skipping docker-php-ext-install"; \
       fi \
    && a2enmod rewrite headers mime dir expires alias \
    && sed -i 's/AllowOverride None/AllowOverride All/g' /etc/apache2/apache2.conf \
    && printf '%s\\n' 'ServerName localhost' > /etc/apache2/conf-available/deployer-server-name.conf \
    && a2enconf deployer-server-name \
    && echo 'opcache.enable=1' >> /usr/local/etc/php/conf.d/opcache-laravel.ini \
    && rm -rf /var/lib/apt/lists/*

COPY --from={_docker_mirror()}/composer:2 /usr/bin/composer /usr/bin/composer

CMD ["apache2-foreground"]
'''
    )

def _operator_package_mirror(setting_name: str, fallback: str) -> str:
    """Read one package mirror independently from the Wagtail settings service."""
    try:
        from core import settings_service

        value = str(getattr(settings_service, setting_name)() or "").strip()
    except Exception as exc:
        logger.warning(
            "Could not resolve %s for the Python base image; using the public fallback (%s).",
            setting_name,
            type(exc).__name__,
        )
        value = ""
    if (
        not value
        or any(char in value for char in ("\r", "\n", "\x00", "\"", "'"))
        or not re.match(
            r"^https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~:/%+-]*)?$",
            value,
            re.IGNORECASE,
        )
    ):
        return fallback
    return value

def _python(version: str) -> BaseImageSpec:
    src = f"{_docker_mirror()}/python:{version}-slim"
    apt_mirror = _operator_package_mirror(
        "mirror_apt",
        "http://deb.debian.org/debian/",
    ).rstrip("/") + "/"
    python_mirror = _operator_package_mirror(
        "mirror_python",
        "https://pypi.org/simple",
    )
    apt_host = re.sub(r"^https?://", "", apt_mirror, flags=re.IGNORECASE).split("/", 1)[0]
    python_host = re.sub(r"^https?://", "", python_mirror, flags=re.IGNORECASE).split("/", 1)[0]
    logger.info(
        "Resolved Python base-image package mirrors apt_host=%s pypi_host=%s",
        apt_host or "unknown",
        python_host or "unknown",
    )
    return BaseImageSpec(
        "python", version, "slim", src, "paas-base/python-slim", f"{_tag_token(version)}-r1",
        f'''FROM {src}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN set -eux; \\
    codename="$(. /etc/os-release && printf '%s' "$VERSION_CODENAME")"; \\
    rm -f /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; \\
    printf '%s\\n' \\
        "deb {apt_mirror} $codename main" \\
        "deb {apt_mirror} $codename-updates main" \\
        > /etc/apt/sources.list; \\
    apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=30 update; \\
    apt-get install -y --no-install-recommends build-essential gcc curl ca-certificates; \\
    python -m pip install --no-cache-dir --retries 2 --timeout 60 --index-url {shlex.quote(python_mirror)} --upgrade pip wheel setuptools; \\
    rm -rf /var/lib/apt/lists/*
CMD ["python"]
'''
    )

def _node(version: str) -> BaseImageSpec:
    src = f"{_docker_mirror()}/node:{version}-alpine"
    return BaseImageSpec(
        "node", version, "alpine", src, "paas-base/node-alpine", f"{_tag_token(version)}-r1",
        f'''FROM {src}\nWORKDIR /app\nRUN corepack enable && npm config set fund false && npm config set audit false\nCMD ["node"]\n'''
    )

def _nginx(version: str) -> BaseImageSpec:
    src = f"{_docker_mirror()}/nginx:{version}"
    return BaseImageSpec(
        "nginx", version, "alpine", src, "paas-base/nginx", f"{_tag_token(version)}-r1",
        f'''FROM {src}\nEXPOSE 80\nCMD ["nginx", "-g", "daemon off;"]\n'''
    )

def _go(version: str) -> BaseImageSpec:
    src = f"{_docker_mirror()}/golang:{version}-alpine"
    return BaseImageSpec(
        "go", version, "alpine", src, "paas-base/go-alpine", f"{_tag_token(version)}-r1",
        f'''FROM {src}\nRUN apk add --no-cache git ca-certificates\nWORKDIR /app\nENV CGO_ENABLED=0\nCMD ["go", "version"]\n'''
    )

def make_specs(config) -> list[BaseImageSpec]:
    platform = str(getattr(config, "platform", "") or "").lower().strip()
    runtime = str(getattr(config, "runtime_version", "") or "").strip()
    specs: list[BaseImageSpec] = []
    if platform in {"php", "laravel", "lumen", "symfony", "codeigniter"}:
        version = _normalize_version(runtime, "8.4")
        specs.append(_php(version))

        # Laravel + Node frontend can arrive with platform="php" when the
        # platform inspector misses the framework marker (for example a
        # deeply nested archive). The structured project model is the
        # authoritative secondary signal and should still enable the cached
        # Node builder.
        project_model = getattr(config, "project_model", None)
        application = None
        try:
            application = project_model.applications[0] if project_model and project_model.applications else None
        except (AttributeError, IndexError, TypeError):
            application = None
        is_laravel = (
            platform == "laravel"
            or str(getattr(application, "kind", "") or "").lower() == "laravel"
        )
        has_frontend = (
            getattr(config, "frontend_root", None) is not None
            or bool(getattr(project_model, "frontends", None))
        )
        if is_laravel and has_frontend:
            specs.append(_node("20"))
    elif platform in {"python", "django", "flask", "fastapi"}:
        specs.append(_python(_normalize_version(runtime, "3.11")))
    elif platform in {"nodejs", "nextjs", "react", "vuejs", "vue", "angular", "vite", "express"}:
        specs.append(_node(_normalize_version(runtime, "20")))
        if platform in {"react", "vuejs", "vue", "angular", "vite"}:
            specs.append(_nginx("alpine"))
    elif platform == "static":
        specs.append(_nginx("alpine"))
    elif platform == "go":
        specs.append(_go(_normalize_version(runtime, "1.21")))
    return specs

def logical_key(spec: BaseImageSpec) -> str:
    """Return the stable configuration key used for resolved base images."""
    if spec.logical_runtime == "php":
        return "base_image"
    if spec.logical_runtime == "node":
        return "node_base_image"
    if spec.logical_runtime == "nginx":
        return "nginx_base_image"
    if spec.logical_runtime == "python":
        return "base_image"
    if spec.logical_runtime == "go":
        return "base_image"
    return "base_image"
