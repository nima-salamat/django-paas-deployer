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


) -> str:
    """Build a production-safe Uvicorn command from detected/runtime settings."""
    profile = dict(profile or {})
    explicit_target = str(profile.get("entrypoint") or "").strip()
    if explicit_target and ":" in explicit_target:
        module, callable_name = explicit_target.rsplit(":", 1)

    target = f"{module}:{callable_name}"
    args = [
        "uvicorn",
        target,
        "--host", "0.0.0.0",
        "--port", str(int(port or 8000)),
        "--workers", str(max(1, int(workers or 1))),
    ]

    app_dir = str(profile.get("app_dir") or "").strip().strip("/")
    if app_dir:
        args.extend(["--app-dir", f"/app/{app_dir}"])
    elif source_root:
        args.extend(["--app-dir", f"/app/{source_root}"])

    if bool(profile.get("proxy_headers", False)):
        args.append("--proxy-headers")
    if profile.get("forwarded_allow_ips") not in (None, ""):
        args.extend(["--forwarded-allow-ips", str(profile["forwarded_allow_ips"])])
    if profile.get("root_path") not in (None, ""):
        args.extend(["--root-path", str(profile["root_path"])])
    if profile.get("log_level") not in (None, ""):
        args.extend(["--log-level", str(profile["log_level"])])
    if profile.get("access_log") is False:
        args.append("--no-access-log")
    if profile.get("factory") is True:
        args.append("--factory")

    for key, flag in (
        ("limit_concurrency", "--limit-concurrency"),
        ("limit_max_requests", "--limit-max-requests"),
        ("limit_max_requests_jitter", "--limit-max-requests-jitter"),
        ("backlog", "--backlog"),
        ("timeout_keep_alive", "--timeout-keep-alive"),
        ("timeout_graceful_shutdown", "--timeout-graceful-shutdown"),
        ("timeout_worker_healthcheck", "--timeout-worker-healthcheck"),
    ):
        value = profile.get(key)
        if value not in (None, ""):
            args.extend([flag, str(value)])

    return " ".join(_shell_quote(part) for part in args)


) -> str:
    workers = max(1, int(workers or 1))
    app_dir = f"/app/{source_root}" if source_root else ""
    if server_type == "asgi":
        app_dir_arg = f" --app-dir {app_dir}" if app_dir else ""
        return (
            f"uvicorn {module}:application "
            f"--host 0.0.0.0 --port 8000 --workers {workers}{app_dir_arg}"
        )
    chdir_arg = f" --chdir {app_dir}" if app_dir else ""
    return (
        f"gunicorn {module}:application "
        f"--bind 0.0.0.0:8000 --workers {workers} --timeout 60{chdir_arg}"
    )


) -> str:
    workers = max(1, int(workers or 1))
    target = f"{module}:{callable_name.rstrip('()')}"
    chdir_arg = f" --chdir /app/{source_root}" if source_root else ""
    if server_type == "asgi" or "fastapi" in module.lower():
        return (
            f"gunicorn {target} "
            f"--worker-class uvicorn.workers.UvicornWorker "
            f"--bind 0.0.0.0:8000 --workers {workers} --timeout 60{chdir_arg}"
        )
    return (
        f"gunicorn {target} --bind 0.0.0.0:8000 "
        f"--workers {workers} --timeout 60{chdir_arg}"
    )


) -> list[str]:
    packages: list[str] = []
    platform = (platform or "").lower()

    if platform in ("django", "flask", "python"):
        packages.append("gunicorn")

    st = (server_type or "").lower()
    if st == "asgi" or "uvicorn" in (web_cmd or "").lower():
        packages.append("uvicorn[standard]")

    if use_celery:
        packages.extend(["celery", "supervisor"])
        if use_beat:
            packages.append("django-celery-beat")

    seen: set[str] = set()
    ordered: list[str] = []
    for p in packages:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(p)
    return ordered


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


) -> str:
    concurrency = max(1, int(concurrency or 1))
    beat_section = (
        _SUPERVISOR_BEAT_SECTION.format(celery_app=celery_app) if celery_beat else ""
    )
    supervisor_conf = _SUPERVISOR_CONF_TEMPLATE.format(
        web_cmd=web_cmd,
        celery_app=celery_app,
        beat_section=beat_section,
        concurrency=concurrency,
    ).strip() + "\n"

    b64 = base64.b64encode(supervisor_conf.encode("utf-8")).decode("ascii")

    lines = [
        "",
        "# --- Supervisor process manager (injected by deployer) ---",
        "RUN mkdir -p /etc/supervisor/conf.d /var/log/supervisor",
        f"RUN echo '{b64}' | base64 -d > /etc/supervisor/conf.d/app.conf",
        "",
        'CMD ["supervisord", "-c", "/etc/supervisor/conf.d/app.conf"]',
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Platform renderers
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


) -> str:
    """
    Pick the directory that ``npm run build`` actually produces.

    Priority (highest first)
    ------------------------
    1. Explicit user override (Deploy.config["build_dir"])
    2. Evidence from the deployment archive (vite vs react-scripts)
    3. ProjectConfig from platforms/ detector (inspect wins over defaults)
    4. Framework / platform heuristics (Vite/Vue/Angular → dist, CRA → build)
    """
    # 1. User override
    if user_build_dir and str(user_build_dir).strip():
        return str(user_build_dir).strip().lstrip("./").rstrip("/")

    # 2. Archive signals – most reliable for the actual zip being built
    tar_signal = _detect_build_dir_from_tar(tar_stream)
    if tar_signal:
        return tar_signal

    # 3. Detector ProjectConfig (only trust non-default-ish values when framework known)
    if project_cfg is not None:
        fw = (getattr(project_cfg, "framework", None) or "").lower()
        for attr in ("build_dir", "output_dir", "static_dir", "publish_dir"):
            val = getattr(project_cfg, attr, None)
            if val and str(val).strip():
                d = str(val).strip().lstrip("./").rstrip("/")
                # If detector says vite-* never keep CRA "build"
                if fw in ("vite-react", "vite", "vite-vue", "vue", "angular") and d == "build":
                    return "dist"
                if fw in ("cra", "create-react-app") and d == "dist":
                    return "build"
                return d
        return _default_spa_build_dir(platform, fw or (info or {}).get("framework"))

    fw = (info or {}).get("framework")
    return _default_spa_build_dir(platform, fw)


) -> str:
    """
    Resolve Apache DocumentRoot relative to ``/var/www/html`` **after**
    the build-context flatten step.

    The image build strips a single top-level archive directory (GitHub
    zips, commit-hash folders, etc.).  Therefore this function always
    returns a path relative to the *application* root, never including
    that outer wrapper directory.

    Returns a relative path such as ``""`` (→ ``/var/www/html``) or
    ``"public"``.  Never returns an absolute path.

    Priority
    --------
    1. Explicit user override (Deploy.config document_root / DOCUMENT_ROOT)
    2. Laravel / Symfony style: shallowest ``…/public/index.php``
    3. Plain PHP: shallowest ``index.php``
    4. Platform inspect hint (``static_dir`` / ``document_root``)
    5. Fallback: ``""`` → ``/var/www/html``
    """
    def _clean_rel(path: str) -> str:
        p = (path or "").replace("\\", "/").strip().lstrip("./").rstrip("/")
        if p in {"", ".", ".."} or p.startswith("/") or "/../" in f"/{p}/":
            return ""
        return p

    def _strip_prefix(rel: str, prefix: str) -> str:
        """Remove a single top-level archive directory from *rel*."""
        if not prefix or not rel:
            return rel
        if rel == prefix:
            return ""
        if rel.startswith(prefix + "/"):
            return rel[len(prefix) + 1 :]
        return rel

    if user_override and str(user_override).strip():
        # User overrides are relative to the app root (post-flatten).
        return _clean_rel(str(user_override))

    names = _php_member_names(tar_stream)
    if not names:
        if project_cfg is not None:
            sd = getattr(project_cfg, "static_dir", None) or getattr(
                project_cfg, "document_root", None
            )
            if sd and str(sd).strip().lower() in ("public", "web", "www"):
                return _clean_rel(str(sd))
        return ""

    file_names = [n for n in names if not n.endswith("/")]
    # The image build strips a single top-level archive directory via
    # flatten_single_toplevel; use the shared helper so every path this
    # function returns is relative to the *post-flatten* build context.
    single_prefix = detect_archive_wrapper(names)

    def _depth(path: str) -> int:
        return path.count("/")

    public_indexes = [
        n for n in file_names
        if n.endswith("/public/index.php") or n == "public/index.php"
    ]
    plain_indexes = [
        n for n in file_names
        if n == "index.php" or n.endswith("/index.php")
    ]

    chosen_index: str | None = None
    if public_indexes:
        chosen_index = min(public_indexes, key=_depth)
    elif plain_indexes:
        chosen_index = min(plain_indexes, key=_depth)

    if chosen_index:
        rel = chosen_index.rsplit("/", 1)[0] if "/" in chosen_index else ""
        # Critical: image build flattens single_prefix, so DocumentRoot
        # must be relative to the *inner* app root.
        return _clean_rel(_strip_prefix(rel, single_prefix))

    if project_cfg is not None:
        sd = getattr(project_cfg, "static_dir", None) or getattr(
            project_cfg, "document_root", None
        )
        if sd and str(sd).strip():
            # project_cfg paths are already relative to the app root
            return _clean_rel(str(sd))

    # No index.php found — still do not return the wrapper dir; after
    # flatten the app root *is* /var/www/html.
    return ""


) -> str:
    """
    Pick the Docker PHP tag (e.g. ``8.4``) for the image.

    Priority: composer.json constraint > explicit config > Laravel default 8.4
    > plain PHP default 8.2.
    """
    from_constraint = _php_min_version(constraint)
    if from_constraint:
        return from_constraint
    if configured and re.match(r"^8\.\d+", str(configured).strip()):
        return str(configured).strip().split("-")[0]
    if is_laravel:
        return "8.4"
    return "8.2"


) -> str:
    """
    Shell entrypoint that:
      1. Ensures vendor/ via composer if missing (Laravel #1 failure mode)
      2. Waits for DB
      3. Runs migrations / schema
      4. Starts Apache
    """
    app_root = "/var/www/html"
    if doc_root_rel:
        if doc_root_rel.endswith("/public"):
            parent = doc_root_rel[: -len("/public")].rstrip("/")
            app_root = f"/var/www/html/{parent}" if parent else "/var/www/html"
        elif doc_root_rel == "public":
            app_root = "/var/www/html"
        else:
            app_root = f"/var/www/html/{doc_root_rel}".rstrip("/") or "/var/www/html"

    safe_schemas = [
        s for s in (schema_files or [])
        if s and ".." not in s and not s.startswith("/") and not s.startswith("\\")
    ]
    schema_list = " ".join(f'"{s}"' for s in safe_schemas)

    lines = [
        "#!/bin/bash",
        "set -e",
        f'APP_ROOT="{app_root}"',
        'cd "$APP_ROOT" 2>/dev/null || cd /var/www/html || true',
        "",
        'DB_HOST="${DB_HOST:-${MYSQL_HOST:-}}"',
        'DB_PORT="${DB_PORT:-${MYSQL_PORT:-3306}}"',
        'DB_USER="${DB_USERNAME:-${DB_USER:-${MYSQL_USER:-root}}}"',
        'DB_PASS="${DB_PASSWORD:-${MYSQL_PASSWORD:-${MYSQL_ROOT_PASSWORD:-}}}"',
        'DB_NAME="${DB_DATABASE:-${MYSQL_DATABASE:-}}"',
        "",
        # ------------------------------------------------------------------
        # Ensure Composer dependencies exist.  Build-time install can be
        # skipped (stale template, missing composer.json detection, network
        # failure).  Without vendor/autoload.php Laravel fatals immediately.
        # ------------------------------------------------------------------
        "ensure_composer_vendor() {",
        '  if [ -f "$APP_ROOT/vendor/autoload.php" ]; then',
        '    echo "[entrypoint] vendor/autoload.php present."',
        "    return 0",
        "  fi",
        '  if [ ! -f "$APP_ROOT/composer.json" ]; then',
        '    echo "[entrypoint] WARNING: no composer.json and no vendor/ — app may fail."',
        "    return 0",
        "  fi",
        '  echo "[entrypoint] vendor/ missing — running composer install ..."',
        "  export COMPOSER_ALLOW_SUPERUSER=1 COMPOSER_MEMORY_LIMIT=-1",
        "  if ! command -v composer >/dev/null 2>&1; then",
        '    echo "[entrypoint] composer binary missing; downloading ..."',
        "    php -r \"copy('https://getcomposer.org/installer', 'composer-setup.php');\" \\",
        "      && php composer-setup.php --install-dir=/usr/local/bin --filename=composer \\",
        "      && rm -f composer-setup.php \\",
        "      || { echo '[entrypoint] ERROR: cannot install composer' >&2; return 1; }",
        "  fi",
        '  cd "$APP_ROOT"',
        "  composer install \\",
        "    --no-dev \\",
        "    --prefer-dist \\",
        "    --no-interaction \\",
        "    --no-progress \\",
        "    --optimize-autoloader \\",
        "    --no-scripts \\",
        "    || { echo '[entrypoint] ERROR: composer install failed' >&2; return 1; }",
        '  if [ ! -f "$APP_ROOT/vendor/autoload.php" ]; then',
        '    echo "[entrypoint] ERROR: vendor/autoload.php still missing after composer install" >&2',
        "    return 1",
        "  fi",
        '  echo "[entrypoint] composer install finished."',
        "  return 0",
        "}",
        "",
        # Always run for Laravel: package:discover, storage, SQLite, APP_KEY.
        "bootstrap_laravel() {",
        '  if [ ! -f "$APP_ROOT/artisan" ]; then return 0; fi',
        '  cd "$APP_ROOT" || return 0',
        '  mkdir -p storage/framework/cache storage/framework/sessions '
        "storage/framework/views storage/logs bootstrap/cache",
        "  chmod -R ug+rwx storage bootstrap/cache 2>/dev/null || true",
        '  DB_CONN="${DB_CONNECTION:-}"',
        '  if [ -z "$DB_CONN" ] && [ -f .env ]; then',
        "    DB_CONN=$(grep -E '^DB_CONNECTION=' .env 2>/dev/null | head -n1 | cut -d= -f2- | tr -d '\\r' | tr -d '\"' | tr -d \"'\")",
        "  fi",
        '  if [ -z "$DB_CONN" ] && [ -f .env.example ]; then',
        "    DB_CONN=$(grep -E '^DB_CONNECTION=' .env.example 2>/dev/null | head -n1 | cut -d= -f2- | tr -d '\\r' | tr -d '\"' | tr -d \"'\")",
        "  fi",
        '  if [ -z "$DB_CONN" ]; then',
        '    if [ -n "$DB_HOST" ]; then DB_CONN="mysql"; else DB_CONN="sqlite"; fi',
        '  fi',
        '  DB_CONN=$(echo "$DB_CONN" | tr "[:upper:]" "[:lower:]")',
        '  export DB_CONNECTION="$DB_CONN"',
        '  if [ "$DB_CONN" = "sqlite" ]; then',
        '    echo "[entrypoint] SQLite detected — ensuring database file"',
        "    mkdir -p database",
        '    DB_FILE="${DB_DATABASE:-}"',
        '    if [ -z "$DB_FILE" ] || [ "$DB_FILE" = "database" ]; then',
        '      DB_FILE="$APP_ROOT/database/database.sqlite"',
        "    fi",
        '    case "$DB_FILE" in',
        "      /*) ;;",
        '      *) DB_FILE="$APP_ROOT/$DB_FILE" ;;',
        "    esac",
        '    if [ ! -f "$DB_FILE" ]; then',
        '      if touch "$DB_FILE" 2>/dev/null; then',
        '        echo "[entrypoint] SQLite database file created at $DB_FILE"',
        '      else',
        '        echo "[entrypoint] WARNING: SQLite database path is not writable: $DB_FILE" >&2',
        '        echo "[entrypoint] Mount a writable volume for SQLite or use an external database." >&2',
        '      fi',
        "    fi",
        '    chmod ug+rw "$DB_FILE" 2>/dev/null || true',
        '    export DB_DATABASE="$DB_FILE"',
        "  fi",
        '  # Runtime environment is injected by the orchestrator/container. Do not create or mutate .env.',
        '  if [ -n "${APP_KEY:-}" ] || [ -n "${DB_CONNECTION:-}" ] || [ -n "${DB_DATABASE:-}" ]; then',
        '    echo "[entrypoint] Using injected container environment; .env creation/mutation disabled."',
        '  elif [ -f .env ]; then',
        '    echo "[entrypoint] Using existing .env because no corresponding injected runtime variables were provided."',
        '  else',
        '    echo "[entrypoint] No .env and no injected APP_KEY/DB_* variables; continuing without creating project files."',
        '  fi',
        '  echo "[entrypoint] Running package:discover ..."',
        '  php artisan package:discover --ansi 2>/dev/null || true',
        '  if [ -z "${APP_KEY:-}" ]; then',
        '    echo "[entrypoint] APP_KEY is not injected; skipping key:generate because runtime filesystem is immutable."',
        '  fi',
        "  php artisan config:clear 2>/dev/null || true",
        "  php artisan view:clear 2>/dev/null || true",
        "  chown -R www-data:www-data storage bootstrap/cache database 2>/dev/null || true",
        "  return 0",
        "}",
        "",
        "wait_for_db() {",
        '  DB_CONN=$(echo "${DB_CONNECTION:-sqlite}" | tr "[:upper:]" "[:lower:]")',
        '  if [ "$DB_CONN" = "sqlite" ]; then',
        '    echo "[entrypoint] SQLite — skip network DB wait."',
        "    return 0",
        "  fi",
        '  if [ -z "$DB_HOST" ]; then return 0; fi',
        '  echo "[entrypoint] Waiting for database at $DB_HOST:$DB_PORT ..."',
        "  for i in $(seq 1 60); do",
        "    if php -r '",
        '      $h=getenv("DB_HOST")?:getenv("MYSQL_HOST");',
        '      $p=(int)(getenv("DB_PORT")?:getenv("MYSQL_PORT")?:3306);',
        '      $u=getenv("DB_USERNAME")?:getenv("DB_USER")?:getenv("MYSQL_USER")?:"root";',
        '      $w=getenv("DB_PASSWORD")?:getenv("MYSQL_PASSWORD")?:getenv("MYSQL_ROOT_PASSWORD")?:"";',
        '      $d=getenv("DB_DATABASE")?:getenv("MYSQL_DATABASE")?:"";',
        "      try { $m=@new mysqli($h,$u,$w,$d?:\\\"\\\",$p); if($m&&!$m->connect_errno){$m->close();exit(0);} } catch(Throwable $e){}",
        "      exit(1);",
        "    ' 2>/dev/null; then",
        '      echo "[entrypoint] Database is reachable."; return 0;',
        "    fi",
        "    sleep 2",
        "  done",
        '  echo "[entrypoint] WARNING: database not reachable after 120s; continuing."',
        "  return 0",
        "}",
        "",
        "run_laravel_migrate() {",
        '  if [ ! -f "$APP_ROOT/artisan" ]; then return 0; fi',
        '  cd "$APP_ROOT" || return 0',
        '  DB_CONN=$(echo "${DB_CONNECTION:-}" | tr "[:upper:]" "[:lower:]")',
        '  if [ -z "$DB_CONN" ] && [ -f .env ]; then',
        "    DB_CONN=$(grep -E '^DB_CONNECTION=' .env 2>/dev/null | head -n1 | cut -d= -f2- | tr -d '\\r' | tr -d '\"' | tr -d \"'\")",
        "  fi",
        '  if [ -z "$DB_CONN" ]; then',
        '    if [ -n "$DB_HOST" ]; then DB_CONN="mysql"; else DB_CONN="sqlite"; fi',
        '  fi',
        '  DB_CONN=$(echo "$DB_CONN" | tr "[:upper:]" "[:lower:]")',
        '  if [ "$DB_CONN" = "sqlite" ]; then',
        "    mkdir -p database",
        '    DB_FILE="${DB_DATABASE:-$APP_ROOT/database/database.sqlite}"',
        '    case "$DB_FILE" in /*) ;; *) DB_FILE="$APP_ROOT/$DB_FILE" ;; esac',
        '    [ -f "$DB_FILE" ] || touch "$DB_FILE" 2>/dev/null || true',
        '    export DB_CONNECTION=sqlite',
        '    export DB_DATABASE="$DB_FILE"',
        "  fi",
        '  echo "[entrypoint] Running Laravel migrations (DB_CONNECTION=$DB_CONN)..."',
        '  php artisan migrate --force || {',
        '    echo "[entrypoint] ERROR: artisan migrate failed; refusing to start the candidate runtime." >&2',
        '    return 1',
        '  }',
        '  echo "[entrypoint] Laravel migrations finished."',
        "}",
        "",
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


) -> str:
    """Inject composer (build) + migration entrypoint (runtime) into PHP image."""
    is_laravel = bool(info.get("is_laravel") or info.get("has_artisan"))
    has_composer = bool(info.get("has_composer"))
    schema_files = list(info.get("schema_files") or [])
    composer_meta = info.get("composer") or {}
    composer_exts = list(composer_meta.get("extensions") or [])
    if composer_exts:
        dockerfile = _inject_php_extensions(dockerfile, composer_exts)
    writable_dirs = list(info.get("writable_dirs") or [])
    if is_laravel:
        for d in ("storage", "bootstrap/cache"):
            if d not in writable_dirs:
                writable_dirs.append(d)

    # Archives often contain a single top-level project directory. The Apache
    # document root may therefore be /var/www/html/<project>/public while
    # composer/artisan must execute from /var/www/html/<project>.
    app_root = "/var/www/html"
    rel = (doc_root_rel or "").strip().strip("/")
    if rel:
        if rel == "public" or rel.endswith("/public"):
            parent = rel[:-7].rstrip("/") if rel.endswith("/public") else ""
            app_root = f"/var/www/html/{parent}" if parent else "/var/www/html"
        else:
            app_root = f"/var/www/html/{rel}"

    # ------------------------------------------------------------------
    # ALWAYS install composer deps for Laravel / any project with
    # composer.json when vendor/autoload.php is missing.
    # Do NOT trust the template: DB templates are often stale and lack
    # this step.  Strip any prior incomplete composer RUN then inject
    # a known-good block after COPY.
    # ------------------------------------------------------------------
    needs_vendor = (is_laravel or has_composer) and not info.get("has_vendor")
    if needs_vendor:
        # Remove previous injected composer blocks to avoid duplicates
        dockerfile = re.sub(
            r"\n# --- Composer dependencies \(injected by deployer\) ---[\s\S]*?"
            r"(?=\n(?:# ---|COPY|RUN|WORKDIR|EXPOSE|CMD|ENTRYPOINT|ENV|FROM)|$)",
            "\n",
            dockerfile,
            count=1,
        )
        # Ensure composer binary is present even if template already
        # mentioned "composer install" without shipping the binary.
        has_composer_bin = bool(
            re.search(
                r"COPY\s+--from=\S*composer\S*\s+/usr/bin/composer",
                dockerfile,
                re.IGNORECASE,
            )
        )
        composer_block = (
            "\n# --- Composer dependencies (injected by deployer) ---\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
            "        git unzip libzip-dev \\\n"
            "    && (docker-php-ext-install zip 2>/dev/null || true) \\\n"
            "    && rm -rf /var/lib/apt/lists/*\n"
        )
        if not has_composer_bin:
            composer_block += (
                f"COPY --from={MIRROR_DOCKER}/composer:2 /usr/bin/composer /usr/bin/composer\n"
            )
        composer_mirror = _resolve_composer_mirror()
        mirror_setup = ""
        if composer_mirror:
            if not re.match(r"^https?://[^\s'\"`;&|<>]+/?$", composer_mirror):
                raise DeploymentValidationError(
                    f"Invalid Composer mirror URL: {composer_mirror!r}",
                    stage="dockerfile_generation",
                    details={"mirror": composer_mirror},
                )
            mirror_setup = (
                f"    && composer config -g repo.packagist composer {composer_mirror} \\\n"
                "    && composer config -g secure-http false \\\n"
            )
        composer_block += (
            f"RUN cd {app_root} \\\n"
            "    && if [ ! -f composer.json ]; then \\\n"
            "         echo 'ERROR: composer.json not found in app root' >&2; exit 1; \\\n"
            "       fi \\\n"
            + mirror_setup
            + "    && COMPOSER_ALLOW_SUPERUSER=1 COMPOSER_MEMORY_LIMIT=-1 \\\n"
            "       composer install \\\n"
            "         --no-dev \\\n"
            "         --prefer-dist \\\n"
            "         --no-interaction \\\n"
            "         --no-progress \\\n"
            "         --optimize-autoloader \\\n"
            "         --no-scripts \\\n"
            "    && test -f vendor/autoload.php \\\n"
            "    && echo 'composer install OK' \\\n"
            "    && chown -R www-data:www-data vendor 2>/dev/null || true\n"
        )
        # Insert after the last "COPY . /var/www/html" so sources exist first
        if re.search(r"^COPY\s+\.\s+/var/www/html/?\s*$", dockerfile, re.MULTILINE):
            # Insert after the LAST matching COPY (template may have only one)
            matches = list(
                re.finditer(
                    r"^COPY\s+\.\s+/var/www/html/?\s*$",
                    dockerfile,
                    flags=re.MULTILINE,
                )
            )
            if matches:
                m = matches[-1]
                dockerfile = (
                    dockerfile[: m.end()]
                    + "\n"
                    + composer_block
                    + dockerfile[m.end() :]
                )
            else:
                dockerfile = dockerfile.rstrip() + "\n" + composer_block
        else:
            dockerfile = dockerfile.rstrip() + "\n" + composer_block

        if logger:
            logger.info(
                "dockerfile_generation",
                f"Injected composer install at {app_root}.",
                progress=15,
                details={
                    "app_root": app_root,
                    "is_laravel": is_laravel,
                    "has_composer": has_composer,
                },
            )

    if writable_dirs:
        safe_dirs = [
            d.strip().lstrip("./")
            for d in writable_dirs
            if d and ".." not in str(d) and not str(d).startswith("/")
        ]
        if safe_dirs:
            dirs_str = " ".join(f"{app_root}/{d}" for d in safe_dirs)
            chmod_block = (
                "\n# --- Writable dirs (Laravel storage etc.) ---\n"
                f"RUN mkdir -p {dirs_str} "
                f"&& chown -R www-data:www-data {dirs_str} "
                f"&& chmod -R ug+rwx {dirs_str}\n"
            )
            dockerfile = dockerfile.rstrip() + "\n" + chmod_block

    # Always inject entrypoint when Laravel or composer project — the
    # entrypoint re-runs composer install if vendor/ is missing at runtime.
    need_entrypoint = is_laravel or bool(schema_files) or has_composer
    if need_entrypoint:
        script = _php_entrypoint_script(
            is_laravel=is_laravel,
            schema_files=schema_files,
            doc_root_rel=doc_root_rel or "",
        )
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        entry_block = (
            "\n# --- PHP bootstrap entrypoint (composer + migrate) ---\n"
            f"RUN echo '{b64}' | base64 -d > /usr/local/bin/paas-php-entrypoint.sh \\\n"
            "    && chmod +x /usr/local/bin/paas-php-entrypoint.sh\n"
            'ENTRYPOINT ["/usr/local/bin/paas-php-entrypoint.sh"]\n'
        )
        dockerfile = _strip_cmd_entrypoint(dockerfile)
        dockerfile = dockerfile.rstrip() + "\n" + entry_block

    if logger:
        logger.info(
            "dockerfile_generation",
            "PHP runtime bootstrap configured.",
            progress=15,
            details={
                "is_laravel": is_laravel,
                "has_composer": has_composer,
                "schema_files": schema_files,
                "entrypoint": need_entrypoint,
            },
        )
    return dockerfile


) -> dict:
    """Detect the frontend project inside a Laravel deployment archive.

    The archive is the build context.  The Laravel application root and the
    frontend project root are resolved independently so a layout such as::

        project/
          backend/        # Laravel
          frontend/       # Vite/React

    still builds ``frontend`` with the correct working directory while the
    runtime remains rooted at ``backend``.

    Returns a stable detection record including ``package_json_path`` and
    ``frontend_root`` (relative to the POST-FLATTEN build context; ``.``
    means the archive root).  Detection is delegated to
    ``project_model.build_project_model_from_tar`` so the same rules as the
    bridge/plugin layer apply; ``project_model`` (when already attached to
    the config) is used directly instead of re-walking the tar.
    """
    info: dict = {
        "kind": "",
        "has_package_json": False,
        "build_script": "build",
        "package_manager": "npm",
        "detected_files": [],
        "package_json_path": None,
        "frontend_root": None,
        "laravel_root": None,
    }
    if project_model is not None:
        model_info = frontend_info_from_model(project_model)
        if model_info is not None:
            info.update(model_info)
            if logger is not None:
                logger.info(
                    "frontend_detection",
                    f"Detected Laravel frontend kind='{info['kind'] or 'none'}', "
                    f"package_manager='{info['package_manager']}', "
                    f"build_script='{info['build_script']}', "
                    f"package_json='{info['package_json_path']}', "
                    f"frontend_root='{info['frontend_root']}'.",
                    progress=progress,
                    details={**info, "source": "project_model"},
                )
            return info
        # A ProjectModel produced by the filesystem inspector can be
        # incomplete (depth limits, stale indexes, or an earlier detection
        # failure). Never let an empty model suppress a second, authoritative
        # scan of the actual Docker build context.
        if tar_stream is not None:
            try:
                from .project_model import build_project_model_from_tar
                fallback_model = build_project_model_from_tar(tar_stream)
                fallback_info = frontend_info_from_model(fallback_model)
                if fallback_info is not None:
                    info.update(fallback_info)
                    if logger is not None:
                        logger.info(
                            "frontend_detection",
                            "Recovered Laravel frontend from the Docker build context after the attached ProjectModel returned no frontend.",
                            progress=progress,
                            details={
                                **info,
                                "source": "tar_fallback",
                                "fallback_flattened_wrapper": getattr(
                                    fallback_model, "flattened_wrapper", None
                                ),
                            },
                        )
                    return info
            except Exception as exc:
                if logger is not None:
                    logger.warning(
                        "frontend_detection",
                        f"Fallback tar frontend detection failed: {exc}",
                        progress=progress,
                        details={"reason": "tar_fallback_exception", "exception": str(exc)},
                    )

        # Both detection paths found no frontend — still report the Laravel
        # application root so the runtime logs stay observable.
        info["laravel_root"] = getattr(project_model, "application_root", ".") or "."
        if logger is not None:
            logger.info(
                "frontend_detection",
                "No usable frontend project was found in the Laravel archive; no frontend build step will be injected.",
                progress=progress,
                details={**info, "reason": "no_frontend"},
            )
        return info

    if tar_stream is None:
        if logger is not None:
            logger.info(
                "frontend_detection",
                "Laravel frontend detection skipped: no tar stream available.",
                progress=progress,
                details={**info, "reason": "no_tar_stream"},
            )
        return info

    from .project_model import build_project_model_from_tar

    try:
        model = build_project_model_from_tar(tar_stream)
        model_info = frontend_info_from_model(model)
    except Exception as exc:
        if logger is not None:
            logger.warning(
                "frontend_detection",
                f"Laravel frontend detection failed: {exc}",
                progress=progress,
                details={"reason": "exception", "exception": str(exc)},
            )
        return info

    if not model_info:
        # No frontend detected — still report the Laravel application root
        # (post-flatten) so runtime logs stay observable.
        info["laravel_root"] = getattr(model, "application_root", ".") or "."
        if logger is not None:
            logger.info(
                "frontend_detection",
                "No package.json found in the Laravel archive; no frontend build step will be injected.",
                progress=progress,
                details={**info, "reason": "no_package_json"},
            )
        return info

    info.update(model_info)
    if logger is not None:
        logger.info(
            "frontend_detection",
            f"Detected Laravel frontend kind='{info['kind'] or 'none'}', "
            f"package_manager='{info['package_manager']}', "
            f"build_script='{info['build_script']}', "
            f"package_json='{info['package_json_path']}', "
            f"frontend_root='{info['frontend_root']}'.",
            progress=progress,
            details={
                **info,
                "flattened_wrapper": getattr(model, "flattened_wrapper", None),
                "applications": model.to_dict()["applications"] if hasattr(model, "to_dict") else [],
            },
        )
    return info


) -> str:
    """Inject a real Node build for Laravel/Inertia/Vite projects.

    Build tooling is installed with dev dependencies because Vite/React/
    TypeScript normally live there. A failed build is fatal: silently
    accepting ``npm run build || true`` used to produce a healthy-looking
    Laravel container with missing frontend assets.

    The npm/pnpm/yarn registry is automatically pointed at the operator's
    configured mirror (``mirror.npm`` SystemSetting) when it differs from
    the public default. The tenant can override the mirror per-deploy via
    ``config.frontend.npm_registry``.
    """
    front = ""
    package_manager = "npm"
    build_command = None
    install_command = None
    frontend_source_kind = "auto"   # auto | user_override | env
    frontend_source_pm = "auto"
    if config is not None:
        frontend_options = getattr(config, "frontend", None) or {}
        frontend_options = dict(frontend_options) if isinstance(frontend_options, dict) else {}
        env = getattr(config, "environment", None) or {}
        if isinstance(env, dict):
            front = env.get("FRONT_BUILD_PLATFORM") or env.get("FRONTEND_BUILD") or ""
            if front:
                frontend_source_kind = "env"
        if not front:
            front = (
                frontend_options.get("platform")
                or frontend_options.get("kind")
                or getattr(config, "front_build_platform", None)
                or ""
            )
            if front:
                frontend_source_kind = "user_override"
        # Package manager can be supplied as:
        #   - config.frontend.package_manager  (newest, preferred)
        #   - config.package_manager            (top-level convenience field)
        pm_from_user = str(
            frontend_options.get("package_manager")
            or getattr(config, "package_manager", None)
            or ""
        ).strip().lower()
        if pm_from_user:
            package_manager = pm_from_user
            frontend_source_pm = "user_override"
        build_command = frontend_options.get("build_command") or frontend_options.get("command")
        install_command = frontend_options.get("install_command")

    # Prefer the ProjectModel attached by the detector layer (post-flatten
    # paths, single detection pass).  Only fall back to walking the tar
    # when the model is unavailable (detection skipped/failed).
    project_model = None
    if config is not None:
        project_model = getattr(config, "project_model", None)
    detected = _detect_laravel_frontend(
        tar_stream, logger=logger, progress=15, project_model=project_model,
    )
    kind = str(front or detected.get("kind") or "").strip().lower()
    if not kind and not detected.get("has_package_json"):
        # Detection already logged its own "no package.json" line above.
        return dockerfile
    if not kind:
        kind = "node"
    # Only fall back to the detected package manager when the user did
    # not explicitly provide one. This makes ``config.package_manager`` /
    # ``config.frontend.package_manager`` an actual override (otherwise
    # the detected value would silently win because of the OR chain).
    if not package_manager or package_manager == "npm":
        detected_pm = str(detected.get("package_manager") or "npm").lower()
        if detected_pm and detected_pm != "npm":
            package_manager = detected_pm
            if frontend_source_pm == "auto":
                frontend_source_pm = "auto_detected"
    package_manager = (package_manager or "npm").lower()
    if frontend_source_pm == "auto":
        frontend_source_pm = "auto_default"

    # Log which source was used for the kind + package_manager so the user
    # can verify their config (if any) was honored, or that auto-detect
    # took over when they did not supply one.
    if logger is not None:
        logger.info(
            "frontend_resolution",
            f"Using Laravel frontend kind='{kind}' (source={frontend_source_kind}), "
            f"package_manager='{package_manager}' (source={frontend_source_pm}).",
            progress=15,
            details={
                "kind": kind,
                "kind_source": frontend_source_kind,
                "package_manager": package_manager,
                "package_manager_source": frontend_source_pm,
                "user_supplied_build_command": bool(build_command),
                "user_supplied_install_command": bool(install_command),
                "frontend_root": detected.get("frontend_root"),
                "package_json_path": detected.get("package_json_path"),
            },
        )

    script = detected.get("build_script") or "build"
    _frontend_cfg = getattr(config, "frontend", None) or {} if config is not None else {}
    if not isinstance(_frontend_cfg, dict):
        _frontend_cfg = {}
    _path_cfg = _frontend_cfg.get("paths") if isinstance(_frontend_cfg.get("paths"), dict) else {}
    frontend_root = str(_path_cfg.get("root") or _frontend_cfg.get("frontend_root") or detected.get("frontend_root") or ".").replace("\\", "/").strip().strip("/")
    if frontend_root in {"", "."}:
        frontend_root = "."
    elif frontend_root.startswith("/") or ".." in frontend_root.split("/"):
        raise DeploymentValidationError(
            f"Invalid detected frontend root: {frontend_root!r}",
            stage="frontend_detection",
        )

    frontend_prefix = (
        "/var/www/html" if frontend_root == "." else f"/var/www/html/{frontend_root}"
    )

    # Lock files must belong to the selected frontend project. A lockfile in
    # Laravel's root must never silently force the package manager for a
    # separate sibling frontend. The detection record already associates
    # the lockfile with the selected frontend's own directory.
    has_npm_lock = bool(detected.get("has_package_lock"))

    # npm's `ci` is intentionally preferred when a lockfile exists, but a
    # deployment platform must remain resilient to an out-of-sync lockfile.
    # `npm ci` is strict by design and fails with EUSAGE when package.json and
    # package-lock.json differ (for example after dependency updates). In an
    # auto-detected deployment there is no user action available at build time,
    # so fall back to `npm install` and let npm reconcile the lockfile inside
    # the ephemeral image. This preserves reproducible `npm ci` behaviour for
    # healthy lockfiles while preventing a stale lockfile from killing an
    # otherwise valid Vite/Laravel deployment.
    generated_install_command = {
        "npm": "npm ci || npm install" if has_npm_lock else "npm install",
        "pnpm": "corepack enable && (pnpm install --frozen-lockfile || pnpm install)",
        "yarn": "corepack enable && (yarn install --frozen-lockfile || yarn install)",
        "bun": "npm install -g bun && bun install",
    }.get(package_manager, "npm install")
    install_command = str(install_command or generated_install_command).strip()
    generated_build_command = f"{package_manager} run {script}"
    build_command = str(build_command or generated_build_command).strip()

    # User-provided build/install overrides are deliberately restricted to a
    # single executable command. This keeps the new customization surface
    # useful without turning Deploy.config into arbitrary shell execution.
    if install_command != generated_install_command:
        install_command = validate_shell_command(install_command)
    if build_command != generated_build_command:
        build_command = validate_shell_command(build_command)

    # Never duplicate the injector if Dockerfile generation is called twice.
    if "# --- Laravel frontend build (injected) ---" in dockerfile:
        return dockerfile

    node_version = "20"
    if config is not None:
        rv = getattr(config, "runtime_version", None)
        if rv:
            m = re.search(r"(?:node)?\s*[>=~^]*\s*(\d{2})(?:\.\d+)?", str(rv), re.I)
            if m:
                node_version = m.group(1)

    # Resolve the operator-configured npm registry mirror and prepend a
    # `* config set registry <mirror>` step when it differs from the public
    # default. This is what makes `npm ci` / `pnpm install` work in
    # restricted-network regions without the user having to fork the
    # Dockerfile template.
    npm_registry = _resolve_frontend_npm_registry(config)
    if npm_registry and not re.match(r"^https?://[^\s'\"`;&|<>]+/?$", npm_registry):
        raise DeploymentValidationError(
            f"Invalid npm registry URL: {npm_registry!r}",
            stage="frontend_detection",
            details={"registry": npm_registry},
        )
    registry_line = _registry_config_line(package_manager, npm_registry)

    bases = dict(getattr(config, "base_images", {}) or {}) if config is not None else {}
    node_base_image = bases.get("node_base_image")
    build_output = str(
        (_path_cfg.get("output") if isinstance(_path_cfg, dict) else None)
        or (_frontend_cfg.get("build_output") if isinstance(_frontend_cfg, dict) else None)
        or getattr(config, "build_output", None)
        or detected.get("build_output")
        or ""
    ).strip().strip("/")
    if build_output.startswith("./"):
        build_output = build_output[2:]
    if not build_output:
        build_output = (
            "public/build" if kind in {"vite", "mix"}
            else (f"{frontend_root}/dist" if frontend_root != "." else "dist")
        )
    if build_output.startswith("/") or ".." in build_output.split("/"):
        raise DeploymentValidationError(
            f"Invalid frontend build output: {build_output!r}",
            stage="frontend_detection",
        )

    if node_base_image:
        # Cached Node builder. Laravel frontend assets may import files from
        # vendor/ (for example a package-provided Tailwind stylesheet), so the
        # Node stage must see the vendor tree produced by the PHP/composer stage.
        if not re.search(
            r"^FROM\s+[^\n]+\s+AS\s+deployer-backend\s*$",
            dockerfile,
            re.MULTILINE | re.IGNORECASE,
        ):
            dockerfile = re.sub(
                r"^FROM\s+([^\s]+)([ \t]*)$",
                r"FROM \1 AS deployer-backend",
                dockerfile,
                count=1,
                flags=re.MULTILINE,
            )

        laravel_root = str(detected.get("laravel_root") or ".").replace("\\", "/").strip().strip("/")
        if laravel_root in {"", "."}:
            backend_app_root = "/var/www/html"
        else:
            backend_app_root = f"/var/www/html/{laravel_root}"

        stage_lines = [
            "# --- Laravel frontend build (cached Node stage) ---",
            f"FROM {node_base_image} AS deployer-frontend-builder",
            "WORKDIR /frontend",
            "COPY . /frontend/",
            f"COPY --from=deployer-backend {backend_app_root}/vendor /frontend/vendor",
            f"RUN cd {('/frontend' if frontend_root == '.' else '/frontend/' + frontend_root)} \\",
        ]
        if registry_line:
            stage_lines.append(f"    && {registry_line} \\")
        stage_lines.append(f"    && ( {install_command} ) \\")
        stage_lines.append(f"    && {build_command}")
        stage_lines.extend([
            "",
            "FROM deployer-backend AS deployer-final",
            (
                f"COPY --from=deployer-frontend-builder /frontend/{build_output} "
                f"/var/www/html/{build_output}"
            ),
        ])
        dockerfile = dockerfile.rstrip() + "\n" + "\n".join(stage_lines) + "\n"
    else:
        install_lines = [
            "    && rm -rf /var/lib/apt/lists/* \\",
            f"    && cd {frontend_prefix} \\",
        ]
        if registry_line:
            install_lines.append(f"    && {registry_line} \\")
        install_lines.append(f"    && ( {install_command} ) \\")
        install_lines.append(f"    && {build_command}")
        install_lines[-1] = install_lines[-1].rstrip(" \\")
        block = (
            "\n# --- Laravel frontend build (injected) ---\n"
            f"# front_build_platform={kind}\n"
            f"# npm_registry={npm_registry}\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \\\n"
            f"    && curl -fsSL https://deb.nodesource.com/setup_{node_version}.x | bash - \\\n"
            "    && apt-get install -y --no-install-recommends nodejs \\\n"
            + "\n".join(install_lines) + "\n"
        )
        if re.search(r"^EXPOSE\s+", dockerfile, re.M):
            dockerfile = re.sub(r"^(EXPOSE\s+)", block + r"\1", dockerfile, count=1, flags=re.M)
        else:
            dockerfile = dockerfile.rstrip() + "\n" + block

    if logger:
        # Identify which source the npm registry mirror came from so the
        # user can verify the operator-configured ``mirror.npm`` setting
        # is taking effect (or that they overrode it per-deploy via
        # ``config.frontend.npm_registry``).
        registry_source = "default"
        if config is not None:
            frontend_options = getattr(config, "frontend", None) or {}
            if isinstance(frontend_options, dict) and (
                frontend_options.get("npm_registry")
                or frontend_options.get("registry")
            ):
                registry_source = "user_override"
            else:
                env = getattr(config, "environment", None) or {}
                if isinstance(env, dict) and (env.get("MIRROR_NPM") or env.get("NPM_REGISTRY")):
                    registry_source = "env"
                else:
                    registry_source = "operator_setting" if registry_line else "default"
        logger.info(
            "dockerfile_generation",
            f"Laravel frontend build configured: kind='{kind}', "
            f"package_manager='{package_manager}', "
            f"frontend_root='{frontend_root}', "
            f"npm_registry='{npm_registry}' (source={registry_source}), "
            f"install='{install_command}', build='{build_command}'.",
            progress=15,
            details={
                "front_build_platform": kind,
                "kind_source": frontend_source_kind,
                "package_manager": package_manager,
                "package_manager_source": frontend_source_pm,
                "npm_registry": npm_registry,
                "npm_registry_source": registry_source,
                "npm_registry_config_line": registry_line or "(no override)",
                "install_command": install_command,
                "build_command": build_command,
                "frontend_root": frontend_root,
                "frontend_prefix": frontend_prefix,
                "detected_files": detected.get("detected_files", []),
                "package_json_path": detected.get("package_json_path"),
            },
        )
    return dockerfile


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
