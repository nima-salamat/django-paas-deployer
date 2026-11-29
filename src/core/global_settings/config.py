from django.db import models
from django.utils.translation import gettext_lazy as _


APPLICATIONS = [
    "php", "laravel", "python", "django", "nextjs", "nodejs", "flask", "docker", "go",
    "statichtmlcss", "vuejs", "angular", "react", "dotnet",
]

DBS = ["mysql", "postgresql", "mariadb", "mongodb", "redis", "oracle"]

PLATFORM_CHOICES = [
    ("php", "PHP"), ("laravel", "Laravel"), ("python", "Python"), ("django", "Django"),
    ("nextjs", "Next.js"), ("nodejs", "Node.js"), ("flask", "Flask"), ("fastapi", "FastAPI"),
    ("docker", "Docker"), ("go", "Go"), ("statichtmlcss", "Static HTML/CSS"),
    ("vuejs", "Vue.js"), ("angular", "Angular"), ("react", "React"),
    ("dotnet", ".NET"), ("mysql", "MySQL"), ("postgresql", "PostgreSQL"),
    ("mariadb", "MariaDB"), ("mongodb", "MongoDB"), ("redis", "Redis"),
    ("oracle", "Oracle"),
]

# Fallback when DB settings are empty
default_ports = {
    "php": 80, "laravel": 80, "python": None, "django": 8000, "nextjs": 3000, "nodejs": 3000,
    "flask": 5000, "fastapi": 8000, "docker": None, "go": None, "statichtmlcss": 80,
    "vuejs": 80, "angular": 80, "react": 80, "dotnet": 5000,
    "mysql": 3306, "postgresql": 5432, "mariadb": 3306, "mongodb": 27017,
    "redis": 6379, "oracle": 1521,
}

DEFAULT_MAX_APPS = 2


class PlanTypeChoices(models.TextChoices):
    DB = "DB", _("Database")
    APP = "APP", _("Application")
    READY = "READY", _("Ready-made")


class StorageTypeChoices(models.TextChoices):
    SSD = "SSD", _("SSD")
    HDD = "HDD", _("HDD")


class NameChoices(models.TextChoices):
    BRONZE = "Bronze", _("Bronze")
    SILVER = "Silver", _("Silver")
    GOLD = "Gold", _("Gold")
    DIAMOND = "Diamond", _("Diamond")


class VOLUME_MODE_CHOICES(models.TextChoices):
    READ = "r", _("Read-only")
    WRITE = "w", _("Write-only")
    READ_WRITE = "rw", _("Read & Write")


COLORS = [
    "#1abc9c", "#2ecc71", "#3498db", "#9b59b6", "#34495e", "#16a085",
    "#27ae60", "#2980b9", "#8e44ad", "#2c3e50", "#f1c40f", "#e67e22",
    "#e74c3c", "#ecf0f1", "#95a5a6", "#f39c12", "#d35400", "#c0392b",
    "#bdc3c7", "#7f8c8d",
]
COLOR_CHOICES = [(i, j) for i, j in enumerate(COLORS, 0)]


class PaymentChoices(models.TextChoices):
    PAYED = "PAYED"
    NOT_PAYED = "NOT_PAYED"
    CANCELED = "CANCELED"


class SERVICE_STATUS_CHOICES(models.TextChoices):
    STOPPED = "stopped", _("stopped")
    QUEUED = "queued", _("queued")
    DEPLOYING = "deploying", _("deploying")
    RUNNING = "running", _("running")
    FAILED = "failed", _("failed")
    SUCCEEDED = "succeeded", _("succeeded")
    STOPPING = "stopping", _("stopping")


# Code-level fallbacks (DB SystemSetting overrides these at runtime)
MIRROR_DOCKER = "docker.arvancloud.ir"
MIRROR_PYTHON = "https://mirror-pypi.runflare.com/simple"
MIRROR_COMPOSER = "https://package-mirror.liara.ir/repository/composer/"
# Fill this with your preferred npm registry mirror (e.g. a national/cnpm mirror).
# Empty string keeps the public default (https://registry.npmjs.org).
# Runtime also consults SystemSetting key ``mirror.npm`` via settings_service.
MIRROR_NPM = "https://package-mirror.liara.ir/repository/npm/"

DEFAULT_RUNTIME_VERSIONS = {
    "python_version": "3.11",
    "django_python_version": "3.10",
    "node_version": "20",
    "php_version": "8.2",
    "go_version": "1.21",
    "dotnet_version": "6.0",
    "nginx_version": "alpine",
}

DEFAULT_WORKER_COUNT = 1
DEFAULT_SPA_BUILD_DIR = "dist"
DEFAULT_EXPOSE_PORT = 80
MAX_DEPLOY_TIME_MINUTE = 20


class Config:
    """Dockerfile templates — placeholders filled by DeploymentHelper."""

    php = """
FROM {MIRROR_DOCKER}/php:{php_version}-apache

ENV APACHE_DOCUMENT_ROOT=/var/www/html
ENV COMPOSER_ALLOW_SUPERUSER=1
ENV COMPOSER_MEMORY_LIMIT=-1

WORKDIR /var/www/html

RUN apt-get update && apt-get install -y --no-install-recommends git unzip libzip-dev \
    && docker-php-ext-install -j$(nproc) mysqli pdo pdo_mysql opcache zip \
    && a2enmod rewrite headers \
    && sed -i 's/AllowOverride None/AllowOverride All/g' /etc/apache2/apache2.conf \
    && (grep -q '^ServerName ' /etc/apache2/apache2.conf || echo 'ServerName localhost' >> /etc/apache2/apache2.conf) \
    && echo "opcache.enable=1" >> /usr/local/etc/php/conf.d/opcache.ini \
    && rm -rf /var/lib/apt/lists/*

COPY --from={MIRROR_DOCKER}/composer:2 /usr/bin/composer /usr/bin/composer
COPY . /var/www/html/

RUN if [ -n "{MIRROR_COMPOSER}" ]; then composer config -g repo.packagist composer {MIRROR_COMPOSER}; composer config -g secure-http false; fi \
    && if [ -f composer.json ]; then \
         composer install --no-dev --prefer-dist --no-interaction --no-progress --optimize-autoloader --no-scripts \
         || composer install --no-dev --prefer-dist --no-interaction --no-progress --optimize-autoloader --no-scripts --ignore-platform-reqs; \
         test -f vendor/autoload.php; \
       fi \
    && chown -R www-data:www-data /var/www/html

EXPOSE {port}
CMD ["apache2-foreground"]
"""

    laravel = """
FROM {MIRROR_DOCKER}/php:{php_version}-apache

ENV APACHE_DOCUMENT_ROOT=/var/www/html/public
ENV COMPOSER_ALLOW_SUPERUSER=1
ENV COMPOSER_MEMORY_LIMIT=-1
ENV LOG_CHANNEL=stderr

WORKDIR /var/www/html

RUN apt-get update && apt-get install -y --no-install-recommends \
        git unzip libzip-dev libpng-dev libjpeg62-turbo-dev libfreetype6-dev \
        libicu-dev libonig-dev libxml2-dev \
    && docker-php-ext-configure gd --with-freetype --with-jpeg \
    && docker-php-ext-install -j$(nproc) \
        mysqli pdo pdo_mysql opcache zip gd intl bcmath mbstring exif pcntl \
    && a2enmod rewrite headers \
    && sed -i 's/AllowOverride None/AllowOverride All/g' /etc/apache2/apache2.conf \
    && (grep -q '^ServerName ' /etc/apache2/apache2.conf || echo 'ServerName localhost' >> /etc/apache2/apache2.conf) \
    && echo "opcache.enable=1" >> /usr/local/etc/php/conf.d/opcache-laravel.ini \
    && rm -rf /var/lib/apt/lists/*

COPY --from={MIRROR_DOCKER}/composer:2 /usr/bin/composer /usr/bin/composer

COPY . /var/www/html/

# The WHOLE archive stays in the image.  The renderer replaces
# __LARAVEL_APP_ROOT__ with the detected Laravel directory (post-flatten),
# so composer / artisan run inside the real app root even when the app
# lives in a sub-directory next to a sibling frontend project.
# --- Laravel template composer install (app-root aware) ---
RUN cd __LARAVEL_APP_ROOT__\
    && test -f composer.json \
    && if [ -n "{MIRROR_COMPOSER}" ]; then \
         composer config -g repo.packagist composer {MIRROR_COMPOSER}; \
         composer config -g secure-http false; \
       fi \
    && ( composer install --no-dev --prefer-dist --no-interaction --no-progress --optimize-autoloader --no-scripts \
         || composer install --no-dev --prefer-dist --no-interaction --no-progress --optimize-autoloader --no-scripts --ignore-platform-reqs ) \
    && test -f vendor/autoload.php

RUN cd __LARAVEL_APP_ROOT__\
    && mkdir -p storage/framework/cache storage/framework/sessions storage/framework/views storage/logs bootstrap/cache \
    && php artisan package:discover --ansi || true \
    && php artisan config:clear || true \
    && php artisan view:clear || true \
    && chown -R www-data:www-data /var/www/html \
    && chmod -R ug+rwx storage bootstrap/cache \
    && echo "Laravel composer install OK"

EXPOSE {port}
CMD ["apache2-foreground"]
"""

    python = """
FROM {MIRROR_DOCKER}/python:{python_version}-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    PIP_DEFAULT_TIMEOUT={PIP_DEFAULT_TIMEOUT} \\
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt /app/
RUN set -eux; \\
    if ! pip install -i {MIRROR_PYTHON} --trusted-host $(echo {MIRROR_PYTHON} | sed -E 's|https?://([^/]+).*|\\1|') \\
        --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} --upgrade pip; then \\
        echo "PassDeployer: configured PyPI mirror failed; retrying pip from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} --upgrade pip; \\
    fi; \\
    if ! pip install -i {MIRROR_PYTHON} --trusted-host $(echo {MIRROR_PYTHON} | sed -E 's|https?://([^/]+).*|\\1|') \\
        --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} -r requirements.txt; then \\
        echo "PassDeployer: configured PyPI mirror failed for requirements.txt; retrying from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} -r requirements.txt; \\
    fi; \\
    if ! pip install -i {MIRROR_PYTHON} --trusted-host $(echo {MIRROR_PYTHON} | sed -E 's|https?://([^/]+).*|\\1|') \\
        --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} gunicorn uvicorn[standard]; then \\
        echo "PassDeployer: configured PyPI mirror failed for runtime packages; retrying from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} gunicorn uvicorn[standard]; \\
    fi
COPY . /app
EXPOSE {port}
CMD ["gunicorn", "app:app", "--bind", "0.0.0.0:8000", "--workers", "1", "--timeout", "60"]
"""

    django = """
FROM {MIRROR_DOCKER}/python:{django_python_version}-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    PIP_DEFAULT_TIMEOUT={PIP_DEFAULT_TIMEOUT} \\
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN rm -f /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list \\
    && printf '%s\\n' \\
        'deb {MIRROR_APT} trixie main' \\
        'deb {MIRROR_APT} trixie-updates main' \\
        > /etc/apt/sources.list \\
    && apt-get update \\
    && apt-get install -y --no-install-recommends \\
        build-essential pkg-config default-libmysqlclient-dev \\
        libpq-dev python3-dev libjpeg-dev zlib1g-dev \\
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/
RUN set -eux; \\
    if ! pip install -i {MIRROR_PYTHON} --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} --upgrade pip "setuptools<81" wheel; then \\
        echo "PassDeployer: configured PyPI mirror failed; retrying pip from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} --upgrade pip "setuptools<81" wheel; \\
    fi; \\
    if ! pip install -i {MIRROR_PYTHON} --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} -r requirements.txt; then \\
        echo "PassDeployer: configured PyPI mirror failed for requirements.txt; retrying from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} -r requirements.txt; \\
    fi; \\
    if ! pip install -i {MIRROR_PYTHON} --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} gunicorn uvicorn[standard]; then \\
        echo "PassDeployer: configured PyPI mirror failed for runtime packages; retrying from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} gunicorn uvicorn[standard]; \\
    fi
COPY . /app
EXPOSE {port}
CMD ["gunicorn", "{module}:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--timeout", "60"]
"""

    flask = """
FROM {MIRROR_DOCKER}/python:{python_version}-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    FLASK_ENV=production \\
    PIP_DEFAULT_TIMEOUT={PIP_DEFAULT_TIMEOUT} \\
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt /app/
RUN set -eux; \\
    if ! pip install -i {MIRROR_PYTHON} --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} --upgrade pip; then \\
        echo "PassDeployer: configured PyPI mirror failed; retrying pip from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} --upgrade pip; \\
    fi; \\
    if ! pip install -i {MIRROR_PYTHON} --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} -r requirements.txt; then \\
        echo "PassDeployer: configured PyPI mirror failed for requirements.txt; retrying from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} -r requirements.txt; \\
    fi; \\
    if ! pip install -i {MIRROR_PYTHON} --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} gunicorn uvicorn[standard]; then \\
        echo "PassDeployer: configured PyPI mirror failed for runtime packages; retrying from https://pypi.org/simple" >&2; \\
        pip install -i https://pypi.org/simple --no-cache-dir --retries 2 --timeout {PIP_DEFAULT_TIMEOUT} gunicorn uvicorn[standard]; \\
    fi
COPY . /app
EXPOSE {port}
CMD ["gunicorn", "app:app", "--bind", "0.0.0.0:8000", "--workers", "1", "--timeout", "60"]
"""

    nextjs = """
FROM {MIRROR_DOCKER}/node:{node_version}-alpine AS builder
WORKDIR /app
COPY package*.json ./
RUN npm ci || npm install
COPY . .
RUN npm run build
FROM {MIRROR_DOCKER}/node:{node_version}-alpine
WORKDIR /app
ENV NODE_ENV=production
COPY --from=builder /app/.next ./.next
COPY --from=builder /app/public ./public
COPY --from=builder /app/package.json ./package.json
COPY --from=builder /app/node_modules ./node_modules
EXPOSE {port}
CMD ["npm", "start"]
"""

    nodejs = """
FROM {MIRROR_DOCKER}/node:{node_version}-alpine
WORKDIR /app
ENV NODE_ENV=production
COPY package*.json ./
RUN npm ci --omit=dev || npm install --omit=dev
COPY . .
EXPOSE {port}
CMD ["npm", "start"]
"""

    # Docker mode is source-driven. Tenant deployments must provide a
    # Dockerfile or a supported single-service Compose file; there is
    # intentionally no Docker-in-Docker fallback runtime.
    docker = ""

    go = """
FROM {MIRROR_DOCKER}/golang:{go_version}-alpine
WORKDIR /app
COPY . .
RUN go build -o main .
EXPOSE {port}
CMD ["./main"]
"""

    static = """
FROM {MIRROR_DOCKER}/nginx:{nginx_version}
COPY . /usr/share/nginx/html
EXPOSE {port}
CMD ["nginx", "-g", "daemon off;"]
"""

    vue = """
FROM {MIRROR_DOCKER}/node:{node_version}-alpine AS builder
WORKDIR /app
COPY package*.json ./
RUN npm ci || npm install
COPY . .
RUN npm run build
FROM {MIRROR_DOCKER}/nginx:{nginx_version}
COPY --from=builder /app/{build_dir} /usr/share/nginx/html
EXPOSE {port}
CMD ["nginx", "-g", "daemon off;"]
"""

    angular = vue  # same multi-stage shape; build_dir differs per project
    react = vue

    # Fix angular/react properly
    angular = """
FROM {MIRROR_DOCKER}/node:{node_version}-alpine AS builder
WORKDIR /app
COPY package*.json ./
RUN npm ci || npm install
COPY . .
RUN npm run build
FROM {MIRROR_DOCKER}/nginx:{nginx_version}
COPY --from=builder /app/{build_dir} /usr/share/nginx/html
EXPOSE {port}
CMD ["nginx", "-g", "daemon off;"]
"""

    react = """
FROM {MIRROR_DOCKER}/node:{node_version}-alpine AS builder
WORKDIR /app
COPY package*.json ./
__DEPLOY_INSTALL_COMMAND__
COPY . .
__DEPLOY_BUILD_COMMAND__
RUN test -f /app/{build_dir}/index.html \
    && test -d /app/{build_dir} \
    && find /app/{build_dir} -maxdepth 3 -type f \
         \\( -name '*.css' -o -name '*.js' -o -name '*.mjs' \\) \
         | grep -q . \
    || (echo "Frontend build output is missing index.html/CSS/JS assets in /app/{build_dir}" >&2; exit 1)
FROM {MIRROR_DOCKER}/nginx:{nginx_version}
COPY --from=builder /app/{build_dir} /usr/share/nginx/html
EXPOSE {port}
CMD ["nginx", "-g", "daemon off;"]
"""

    dotnet = """
FROM mcr.microsoft.com/dotnet/aspnet:{dotnet_version} AS base
WORKDIR /app
EXPOSE {port}
FROM mcr.microsoft.com/dotnet/sdk:{dotnet_version} AS build
WORKDIR /src
COPY . .
RUN dotnet publish -c Release -o /app/publish
FROM base AS final
WORKDIR /app
COPY --from=build /app/publish .
ENTRYPOINT ["dotnet", "YourAppName.dll"]
"""

    vuejs = vue
    statichtmlcss = static
