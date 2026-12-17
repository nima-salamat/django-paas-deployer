"""
deployments/core/db_deployer.py

Database container deployer for:
    - MySQL
    - MariaDB
    - PostgreSQL
    - MongoDB
    - Redis
    - Oracle

Important MySQL behavior
------------------------
Docker official MySQL environment variables such as:

    MYSQL_ROOT_PASSWORD
    MYSQL_DATABASE
    MYSQL_USER
    MYSQL_PASSWORD

are primarily initialization variables.

If a persistent Docker volume already contains an initialized MySQL
datadir, changing those environment variables does NOT automatically
change existing MySQL users/passwords.

Therefore this deployer does NOT rely only on environment variables.

For MySQL/MariaDB it:

    1. Starts the container.
    2. Waits until mysqld is actually ready.
    3. Connects through the local Unix socket.
    4. Reconciles root credentials.
    5. Creates/updates the requested application user.
    6. Creates the requested database.
    7. Grants the application user access to that database.
    8. Verifies the credentials.

This makes redeploying against an existing persistent volume predictable.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import docker
from docker.errors import APIError, NotFound

from core.global_settings.config import MIRROR_DOCKER
from deployments.common.retry import classify_docker_exception
from deployments.common.exceptions import DeploymentCancelled, StaleDeploymentWorkerError
from deployments.core.exceptions import DeploymentError
from deployments.core.manager.client_manager import Client
from deployments.core.manager.volume_manager import Volume as DockerVolume
from deployments.core.swarm import SwarmRuntime, swarm_enabled
from deployments.common.security import validate_bind_source, validate_docker_name


logger = logging.getLogger(__name__)


def _db_execution_checkpoint(
    *,
    cancel_check: Callable[[], bool] | None = None,
    ownership_check: Callable[[], bool] | None = None,
    stage: str = "database",
) -> None:
    """Enforce cancellation and worker fencing at database lifecycle boundaries."""
    if ownership_check is not None and not ownership_check():
        raise StaleDeploymentWorkerError(
            "Database deployment execution ownership was lost.",
            stage=stage,
            details={"stage": stage, "ownership_lost": True},
        )
    if cancel_check is not None and cancel_check():
        raise DeploymentCancelled(
            "Database deployment was cancelled.",
            stage="cancelled",
            details={"stage": stage},
        )


# ============================================================================
# Images
# ============================================================================

_DB_IMAGES: dict[str, str] = {
    "mysql": "mysql:8.0.36",
    "mariadb": "mariadb:11",
    "postgresql": "postgres:16-alpine",
    "mongodb": "mongo:7",
    "redis": "redis:7-alpine",
    "oracle": "gvenzl/oracle-xe:21-slim",
}


DB_PLATFORMS: frozenset[str] = frozenset(_DB_IMAGES.keys())


_DEFAULT_PORTS: dict[str, int] = {
    "mysql": 3306,
    "mariadb": 3306,
    "postgresql": 5432,
    "mongodb": 27017,
    "redis": 6379,
    "oracle": 1521,
}


SENSITIVE_CONFIG_KEYS: frozenset[str] = frozenset({
    "password",
    "root_password",
    "username",
})


MUTABLE_DB_CONFIG_KEYS: frozenset[str] = frozenset({
    "root_password",
    "password",
    "username",
    "database",
    "port",
    "env",
})


# ============================================================================
# Result
# ============================================================================

@dataclass
class DBDeployResult:
    success: bool
    message: str
    container_name: str
    platform: str
    port: int | None = None
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


# ============================================================================
# Helpers
# ============================================================================

def _clean(value: Any) -> str:
    return str(value or "").strip()


def _resolve_db_replicas(cfg: dict[str, Any], default: int = 1) -> int:
    """Resolve a standalone database replica count.

    A Docker Swarm replica count is not a database replication topology.
    The database deployer currently creates one ordinary database process
    with persistent storage; it does not configure MySQL/InnoDB Cluster,
    PostgreSQL streaming replication, MongoDB replica sets, or Redis
    Sentinel/Cluster. Running multiple independent database processes over
    the same logical volume is unsafe, so fail closed until an engine-specific
    clustering strategy is implemented.
    """
    raw = cfg.get("replicas") if isinstance(cfg, dict) else None
    if raw in (None, ""):
        processes = cfg.get("processes") or [] if isinstance(cfg, dict) else []
        if isinstance(processes, dict):
            processes = [processes]
        if isinstance(processes, (list, tuple)):
            preferred = next(
                (
                    item for item in processes
                    if isinstance(item, dict)
                    and str(item.get("name") or "").strip().lower() in {"web", "database"}
                    and bool(item.get("enabled", True))
                ),
                None,
            )
            candidate = preferred or next(
                (
                    item for item in processes
                    if isinstance(item, dict) and bool(item.get("enabled", True))
                ),
                None,
            )
            if candidate is not None:
                raw = candidate.get("replicas")
    if raw in (None, ""):
        raw = default
    if isinstance(raw, bool):
        raise DeploymentError(
            "Database replicas must be an integer.",
            stage="swarm_validation",
            code="DATABASE_REPLICA_COUNT_INVALID",
        )
    if isinstance(raw, float) and not raw.is_integer():
        raise DeploymentError(
            "Database replicas must be an integer.",
            stage="swarm_validation",
            code="DATABASE_REPLICA_COUNT_INVALID",
        )
    if isinstance(raw, str) and not re.fullmatch(r"[+-]?\\d+", raw.strip()):
        raise DeploymentError(
            "Database replicas must be an integer.",
            stage="swarm_validation",
            code="DATABASE_REPLICA_COUNT_INVALID",
        )
    try:
        replicas = int(raw)
    except (TypeError, ValueError) as exc:
        raise DeploymentError(
            "Database replicas must be an integer.",
            stage="swarm_validation",
            code="DATABASE_REPLICA_COUNT_INVALID",
        ) from exc
    if replicas != 1:
        raise DeploymentError(
            "Standalone database deployments support exactly one replica. "
            "A database cluster requires an engine-specific replication topology.",
            stage="swarm_validation",
            code="DATABASE_CLUSTER_UNSUPPORTED",
            user_message=(
                "This database deployment supports one replica. "
                "Multi-replica database clusters are not enabled for this database engine."
            ),
            details={"requested_replicas": replicas, "supported_replicas": 1},
        )
    return replicas

def _format_image_pull_failure(full_image: str, exc: BaseException) -> tuple[str, dict[str, Any]]:
    """Translate registry/Docker pull failures into safe user-facing diagnostics."""
    failure = classify_docker_exception(exc, stage="image_pull")
    raw = str(exc or "").strip()
    lowered = raw.lower()
    mirror = _clean(MIRROR_DOCKER).rstrip("/")
    registry = mirror if mirror and str(full_image).startswith(mirror + "/") else ""

    if "lookup " in lowered and "i/o timeout" in lowered:
        message = (
            f"Could not reach the configured Docker registry mirror '{registry or 'configured mirror'}'. "
            f"The mirror's DNS/network connection timed out while pulling '{full_image}'. "
            "This is usually a temporary registry or network problem. Please retry; "
            "if it continues, switch the Docker registry mirror."
        )
    elif "no such host" in lowered or "temporary failure in name resolution" in lowered:
        message = (
            f"Could not resolve the Docker registry mirror '{registry or 'configured mirror'}' "
            f"while pulling '{full_image}'. Please retry or switch the configured Docker mirror."
        )
    elif failure.http_status in {401, 403}:
        message = (
            f"The configured Docker registry mirror rejected access while pulling '{full_image}'. "
            "Check the registry credentials or mirror configuration."
        )
    elif failure.http_status == 404 or "manifest unknown" in lowered or "not found" in lowered:
        message = (
            f"The Docker registry does not have image '{full_image}'. "
            "Check the database image name/tag or choose a mirror that provides it."
        )
    elif failure.retryable:
        message = (
            f"The Docker registry could not provide image '{full_image}' because of a temporary "
            "infrastructure problem. Please retry; if it persists, check or switch the configured mirror."
        )
    else:
        message = f"Could not pull database image '{full_image}'. Check the image and registry configuration."

    details = {
        "image": str(full_image),
        "registry_mirror": registry,
        "stage": failure.stage,
        "reason_code": failure.reason_code,
        "http_status": failure.http_status,
        "retryable": bool(failure.retryable),
        "technical_error": raw[:4000],
    }
    return message, details


def _mysql_identifier(value: str) -> str:
    """
    Escape a MySQL identifier used inside backticks.
    """
    return _clean(value).replace("`", "``")


def _mysql_string(value: str) -> str:
    """
    Escape a MySQL string literal.

    We explicitly escape backslashes and single quotes because passwords
    may contain characters such as:

        '
        \
        $
        !
        "

    Passwords are never logged.
    """
    value = str(value or "")

    return (
        value
        .replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\x00", "")
    )


def _database_container_labels(container) -> dict[str, str]:
    """Return normalized Docker labels for a raw database container."""
    labels = getattr(container, "labels", None)
    if not isinstance(labels, dict):
        attrs = getattr(container, "attrs", {}) or {}
        labels = (attrs.get("Config") or {}).get("Labels") or {}
    return {str(key): str(value) for key, value in dict(labels or {}).items()}


def _assert_database_container_identity(
    container,
    *,
    container_name: str,
    platform: str | None = None,
    service_id: str | None = None,
) -> dict[str, str]:
    """Prove a named Docker container is a PassDeployer database before mutation.

    Older managed database containers predate the explicit service.id label.
    They may be adopted only when both the managed-by and database-platform
    labels match the canonical service container name. A present but
    mismatched service identity is never treated as legacy.
    """
    labels = _database_container_labels(container)
    if labels.get("managed-by") != "django-paas-deployer":
        raise DeploymentError(
            f"Refusing to mutate database container '{container_name}': it is not owned by PassDeployer.",
            stage="container_ownership",
            code="DATABASE_CONTAINER_OWNERSHIP_MISMATCH",
            details={"container": container_name, "labels": labels},
        )
    if labels.get("platform-type") != "DB":
        raise DeploymentError(
            f"Refusing to mutate container '{container_name}': it is not marked as a database runtime.",
            stage="container_ownership",
            code="DATABASE_CONTAINER_OWNERSHIP_MISMATCH",
            details={"container": container_name, "labels": labels},
        )
    if platform and labels.get("platform") != str(platform):
        raise DeploymentError(
            f"Refusing to mutate database container '{container_name}' for a different platform.",
            stage="container_ownership",
            code="DATABASE_CONTAINER_PLATFORM_MISMATCH",
            details={
                "container": container_name,
                "expected_platform": str(platform),
                "actual_platform": labels.get("platform"),
            },
        )
    owner = labels.get("service.id") or labels.get("passdeployer.service")
    if owner and service_id and owner != str(service_id):
        raise DeploymentError(
            f"Refusing to mutate database container '{container_name}': service ownership does not match.",
            stage="container_ownership",
            code="DATABASE_CONTAINER_OWNERSHIP_MISMATCH",
            details={
                "container": container_name,
                "expected_service_id": str(service_id),
                "actual_service_id": owner,
            },
        )
    # A modern service-owned database must carry its owner label. The only
    # accepted ownerless record is a pre-label legacy container with exact
    # PassDeployer + DB + platform provenance and the canonical service name.
    if service_id and not owner and (
        labels.get("managed-by") != "django-paas-deployer"
        or labels.get("platform-type") != "DB"
        or not labels.get("platform")
    ):
        raise DeploymentError(
            f"Refusing to adopt legacy database container '{container_name}' without sufficient provenance.",
            stage="container_ownership",
            code="DATABASE_CONTAINER_OWNERSHIP_UNKNOWN",
            details={"container": container_name, "labels": labels},
        )
    return labels


def _assert_database_service_container_name(
    container_name: str,
    *,
    service_id: str,
) -> None:
    """Bind a requested DB runtime name to the persisted owning Service.

    This is especially important for legacy containers that predate the
    service.id Docker label. Their generic managed/DB/platform labels are
    insufficient on their own; the supplied Service must still resolve and
    derive the exact same canonical Docker name.
    """
    from services.models import Service

    owner_id = str(service_id or "").strip()
    if not owner_id:
        raise DeploymentError(
            "A database Service owner identity is required.",
            stage="container_ownership",
            code="DATABASE_SERVICE_OWNER_REQUIRED",
            details={"container": str(container_name or "")},
        )
    try:
        service = Service.objects.get(pk=owner_id)
    except Service.DoesNotExist as exc:
        raise DeploymentError(
            f"Database Service owner '{owner_id}' no longer exists; refusing name-based runtime removal.",
            stage="container_ownership",
            code="DATABASE_SERVICE_OWNER_NOT_FOUND",
            details={"container": str(container_name or ""), "service_id": owner_id},
        ) from exc

    expected_name = str(service.get_docker_service_name())
    actual_name = str(container_name or "").strip()
    if actual_name != expected_name:
        raise DeploymentError(
            f"Database container '{actual_name}' does not belong to Service '{owner_id}'.",
            stage="container_ownership",
            code="DATABASE_CONTAINER_NAME_MISMATCH",
            details={
                "container": actual_name,
                "service_id": owner_id,
                "expected_container_name": expected_name,
            },
        )


def _safe_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# ============================================================================
# Environment builders
# ============================================================================

def _mysql_env(cfg: dict[str, Any]) -> dict[str, str]:
    """
    Build environment for MySQL/MariaDB.

    ONLY root credentials (and optional database name) go into env.
    These are used by the official entrypoint solely on FIRST init of
    an empty data volume.

    Application username/password are NEVER passed as env vars.
    They are always created/updated by _reconcile_mysql_credentials
    after the server is ready — same path for new and existing volumes.
    """

    root_password = _clean(
        cfg.get("root_password") or cfg.get("password")
    )
    database = _clean(cfg.get("database"))

    if not root_password:
        raise DeploymentError(
            "MySQL/MariaDB requires a non-empty root_password "
            "(or password).",
            stage="validation",
            details={"platform": "mysql"},
        )

    env: dict[str, str] = {
        "MYSQL_ROOT_PASSWORD": root_password,
        # MariaDB official image also accepts this alias
        "MARIADB_ROOT_PASSWORD": root_password,
    }

    if database:
        env["MYSQL_DATABASE"] = database
        env["MARIADB_DATABASE"] = database

    # MYSQL_USER / MYSQL_PASSWORD intentionally omitted.

    return env


def _postgres_env(cfg: dict[str, Any]) -> dict[str, str]:
    password = _clean(cfg.get("password"))

    if not password:
        raise DeploymentError(
            "PostgreSQL requires a non-empty password.",
            stage="validation",
            details={"platform": "postgresql"},
        )

    env = {
        "POSTGRES_PASSWORD": password,
    }

    username = _clean(cfg.get("username"))
    database = _clean(cfg.get("database"))

    if username:
        env["POSTGRES_USER"] = username

    if database:
        env["POSTGRES_DB"] = database

    return env


def _mongo_env(cfg: dict[str, Any]) -> dict[str, str]:
    username = _clean(cfg.get("username")) or "root"
    password = _clean(cfg.get("password"))

    if not password:
        raise DeploymentError(
            "MongoDB requires a non-empty password.",
            stage="validation",
            details={"platform": "mongodb"},
        )

    env = {
        "MONGO_INITDB_ROOT_USERNAME": username,
        "MONGO_INITDB_ROOT_PASSWORD": password,
    }

    database = _clean(cfg.get("database"))

    if database:
        env["MONGO_INITDB_DATABASE"] = database

    return env


def _redis_env(cfg: dict[str, Any]) -> dict[str, str]:
    return {}


def _oracle_env(cfg: dict[str, Any]) -> dict[str, str]:
    password = _clean(cfg.get("password"))

    if not password:
        raise DeploymentError(
            "Oracle requires a non-empty password.",
            stage="validation",
            details={"platform": "oracle"},
        )

    return {
        "ORACLE_PASSWORD": password,
        "ORACLE_PWD": password,
    }


_ENV_BUILDERS: dict[str, Any] = {
    "mysql": _mysql_env,
    "mariadb": _mysql_env,
    "postgresql": _postgres_env,
    "mongodb": _mongo_env,
    "redis": _redis_env,
    "oracle": _oracle_env,
}


# ============================================================================
# Validation
# ============================================================================

_REQUIRED_FIELDS: dict[str, list[str]] = {
    "mysql": ["root_password"],
    "mariadb": ["root_password"],
    "postgresql": ["password"],
    "mongodb": ["username", "password"],
    "redis": [],
    "oracle": ["password"],
}


def validate_db_config(
    platform: str,
    cfg: dict[str, Any],
) -> list[str]:

    errors: list[str] = []

    if platform not in DB_PLATFORMS:
        return [f"Unsupported database platform '{platform}'."]

    # ------------------------------------------------------------------------
    # MySQL / MariaDB
    # ------------------------------------------------------------------------

    if platform in ("mysql", "mariadb"):

        root_password = _clean(
            cfg.get("root_password") or cfg.get("password")
        )

        if not root_password:
            errors.append(
                "MySQL/MariaDB requires a non-empty "
                "'root_password' or 'password'."
            )

        username = _clean(cfg.get("username"))

        if username:

            if username.lower() == "root":
                errors.append(
                    "Do not use 'root' as the application username. "
                    "Use a separate application user."
                )

            if not _clean(cfg.get("password")) and not root_password:
                errors.append(
                    "A password is required when username is provided."
                )

    # ------------------------------------------------------------------------
    # PostgreSQL
    # ------------------------------------------------------------------------

    elif platform == "postgresql":

        if not _clean(cfg.get("password")):
            errors.append(
                "PostgreSQL requires a non-empty 'password'."
            )

    # ------------------------------------------------------------------------
    # MongoDB
    # ------------------------------------------------------------------------

    elif platform == "mongodb":

        if not _clean(cfg.get("username")):
            errors.append(
                "MongoDB requires 'username'."
            )

        if not _clean(cfg.get("password")):
            errors.append(
                "MongoDB requires 'password'."
            )

    # ------------------------------------------------------------------------
    # Oracle
    # ------------------------------------------------------------------------

    elif platform == "oracle":

        if not _clean(cfg.get("password")):
            errors.append(
                "Oracle requires 'password'."
            )

    # ------------------------------------------------------------------------
    # Port
    # ------------------------------------------------------------------------

    port = cfg.get("port")

    if port is not None:

        try:
            port_int = int(port)

            if not 1 <= port_int <= 65535:
                errors.append(
                    f"port {port_int} is outside valid range 1-65535."
                )

        except (TypeError, ValueError):
            errors.append(
                f"port '{port}' is not a valid integer."
            )

    # ------------------------------------------------------------------------
    # MySQL database name
    # ------------------------------------------------------------------------

    if platform in ("mysql", "mariadb"):

        database = _clean(cfg.get("database"))

        reserved = {
            "mysql",
            "sys",
            "information_schema",
            "performance_schema",
        }

        if database.lower() in reserved:
            errors.append(
                f"database '{database}' is reserved by MySQL/MariaDB."
            )

    return errors


# ============================================================================
# MySQL readiness
# ============================================================================

def _mysql_is_running(
    client,
    container_name: str,
) -> bool:

    try:
        container = client.containers.get(container_name)
        container.reload()

        return container.status == "running"

    except Exception:
        return False




def _mysql_admin_ping(
    container,
    *,
    platform: str,
    password: str,
) -> tuple[bool, str, str | None]:
    """Probe a MySQL-compatible server using the admin client shipped by its image."""
    normalized_platform = str(platform or "").strip().lower()
    candidates = (
        ("mariadb-admin", "mysqladmin")
        if normalized_platform == "mariadb"
        else ("mysqladmin", "mariadb-admin")
    )
    env = {"MYSQL_PWD": password} if password else None
    last_output = ""

    for executable in candidates:
        try:
            exit_code, output = container.exec_run(
                [
                    executable,
                    "ping",
                    "-uroot",
                    "--protocol=socket",
                    "--silent",
                ],
                environment=env,
            )
        except Exception as exc:
            last_output = str(exc)
            continue

        output_text = (
            output.decode("utf-8", "replace")
            if isinstance(output, (bytes, bytearray))
            else str(output or "")
        )
        if int(exit_code) == 0:
            return True, output_text.strip(), executable

        last_output = output_text.strip()
        lowered = last_output.lower()
        if "executable file not found" not in lowered and "no such file or directory" not in lowered:
            return False, last_output, executable

    return False, last_output, None



def _mysql_logs_show_final_server_without_temp(logs: str) -> bool:
    """Recognize a final MySQL/MariaDB server without a temporary init server.

    Official image entrypoints differ by version and by whether the datadir
    already exists. Some versions explicitly log "Skipping initialization";
    others only emit the server's final "ready for connections" line. The
    caller still requires an authenticated TCP SQL probe, so this log signal
    cannot mistake the official temporary --skip-networking server for the
    final listener.
    """
    lowered = str(logs or "").lower()
    if "skipping initialization" in lowered and any(
        marker in lowered
        for marker in (
            "database directory appears to contain a database",
            "database already exists",
            "database directory already exists",
        )
    ):
        return True
    return any(
        marker in lowered
        for marker in (
            "mariadbd: ready for connections.",
            "/usr/sbin/mysqld: ready for connections.",
            "mysqld: ready for connections.",
        )
    )


def _mysql_wait_until_ready(
    client,
    container_name: str,
    timeout: int = 240,
    *,
    root_password: str = "",
    platform: str = "mysql",
    cancel_check: Callable[[], bool] | None = None,
    ownership_check: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """
    Wait until the OFFICIAL MySQL Docker entrypoint has completely
    finished initialization and the FINAL mysqld instance is ready.

    IMPORTANT:
    A client-admin ping alone is NOT sufficient because the official
    MySQL entrypoint starts a temporary mysqld during initialization.

    We therefore require:

        1. Either official initialization completion + temporary-server shutdown,
           or a final-daemon log path where no temporary server was observed.
        2. Final mysqld to be running.
        3. Admin ping AND an authenticated TCP SQL transport probe.

    The TCP SQL probe is important because the official temporary server is
    started with --skip-networking and cannot pass it, even if the socket-based
    admin ping succeeds. Existing initialized volumes and MySQL image variants
    that do not emit the temporary-server log sequence can therefore reach
    readiness without weakening the transport check.

    After the entrypoint sets MYSQL_ROOT_PASSWORD on the temporary
    server, root requires a password.  Ping without MYSQL_PWD then
    fails with Access Denied and the wait would never succeed —
    so we always pass root_password for the final readiness probe.
    """

    import time

    deadline = time.monotonic() + timeout

    last_status = ""
    last_logs = ""

    initialization_finished = False
    temporary_server_started = False
    temporary_server_stopped = False
    notfound_streak = 0
    root_password = _clean(root_password)

    while time.monotonic() < deadline:
        _db_execution_checkpoint(
            cancel_check=cancel_check,
            ownership_check=ownership_check,
            stage="mysql_readiness",
        )

        try:
            container = client.containers.get(
                container_name
            )

            container.reload()

            status = container.status
            last_status = status
            notfound_streak = 0

            # ------------------------------------------------------------
            # Read current logs
            # ------------------------------------------------------------

            try:

                raw_logs = container.logs(
                    tail=250,
                    timestamps=False,
                )

                logs = (
                    raw_logs.decode(
                        "utf-8",
                        "replace",
                    )
                    if isinstance(
                        raw_logs,
                        (bytes, bytearray),
                    )
                    else str(raw_logs or "")
                )

                last_logs = logs

            except Exception:
                logs = last_logs

            logs_lower = logs.lower()

            # ------------------------------------------------------------
            # Detect official initialization completion
            # ------------------------------------------------------------

            init_done = any(
                marker in logs_lower
                for marker in (
                    "mysql init process done",
                    "mariadb init process done",
                    "[entrypoint]: mysql init process done",
                    "[entrypoint]: mariadb init process done",
                )
            )

            if init_done:
                initialization_finished = True

            # ------------------------------------------------------------
            # Detect temporary server shutdown
            # ------------------------------------------------------------

            temporary_started = "temporary server started" in logs_lower
            if temporary_started:
                temporary_server_started = True

            temporary_stopped = (
                "temporary server stopped" in logs_lower
                or
                "temporary server stop" in logs_lower
            )

            if temporary_stopped:
                temporary_server_stopped = True

            # ------------------------------------------------------------
            # FINAL SERVER readiness
            #
            # We ONLY run mysqladmin ping after the official
            # initialization has finished.  After the entrypoint has
            # applied MYSQL_ROOT_PASSWORD, root requires that password.
            # ------------------------------------------------------------

            # Fresh initialization must prove the temporary server has
            # exited before we trust a successful ping. When the temporary
            # server was never observed, recognize either an explicit existing
            # datadir message or the final daemon's ready log. The subsequent
            # TCP SQL probe is essential: the official temporary server runs
            # with --skip-networking and therefore cannot satisfy this check.
            final_server_without_temp = (
                not temporary_server_started
                and _mysql_logs_show_final_server_without_temp(logs_lower)
            )
            final_server_candidate = (
                initialization_finished and temporary_server_stopped
            ) or final_server_without_temp

            if final_server_candidate and status == "running":

                try:
                    ready, probe_output, _admin = _mysql_admin_ping(
                        container,
                        platform=platform,
                        password=root_password,
                    )
                    if ready:
                        reachable, authenticated, transport_output = _mysql_sql_transport_probe(
                            container,
                            platform=platform,
                            password=root_password,
                            username="root",
                        )
                        if reachable:
                            return (
                                True,
                                "MySQL/MariaDB official initialization completed "
                                "and the final SQL server is accepting TCP connections.",
                            )
                        last_logs = transport_output or probe_output

                except Exception as exc:

                    last_logs = str(exc)

            # ------------------------------------------------------------
            # Do NOT consider the temporary server ready.
            # ------------------------------------------------------------

            if (
                "temporary server started" in logs_lower
                and not initialization_finished
            ):

                time.sleep(1)
                continue

            # ------------------------------------------------------------
            # Container restarting
            # ------------------------------------------------------------

            if status == "restarting":

                time.sleep(1)
                continue

            # ------------------------------------------------------------
            # Created / paused
            # ------------------------------------------------------------

            if status in {
                "created",
                "paused",
            }:

                time.sleep(1)
                continue

            # ------------------------------------------------------------
            # Exited / dead
            # ------------------------------------------------------------

            if status in {
                "exited",
                "dead",
            }:

                restart_policy = {}

                try:

                    restart_policy = (
                        container.attrs
                        .get("HostConfig", {})
                        .get("RestartPolicy", {})
                    )

                except Exception:
                    pass

                restart_name = str(
                    restart_policy.get("Name") or ""
                ).lower()

                if restart_name in {
                    "always",
                    "unless-stopped",
                    "on-failure",
                }:

                    time.sleep(1)
                    continue

                return (
                    False,
                    (
                        f"MySQL container '{container_name}' "
                        f"stopped with status '{status}'.\n\n"
                        f"Last logs:\n"
                        f"{last_logs[-5000:]}"
                    ),
                )

        except NotFound:
            notfound_streak += 1
            if notfound_streak >= 8:
                return (
                    False,
                    (
                        f"MySQL container '{container_name}' "
                        "was removed while waiting for readiness."
                    ),
                )
            time.sleep(1)
            continue

        except Exception as exc:

            last_logs = str(exc)

        time.sleep(1)

    return (
        False,
        (
            f"MySQL official initialization did not complete "
            f"within {timeout} seconds.\n\n"
            f"Status: {last_status}\n\n"
            f"Last logs:\n{last_logs[-5000:]}"
        ),
    )


def _mysql_client_candidates(platform: str) -> tuple[str, ...]:
    """Return MySQL-compatible SQL client candidates for the target image."""
    normalized = str(platform or "mysql").strip().lower()
    if normalized == "mariadb":
        return ("mariadb", "mysql")
    return ("mysql", "mariadb")


def _mysql_cli_missing(output: str) -> bool:
    lowered = str(output or "").lower()
    return (
        "executable file not found" in lowered
        or "no such file or directory" in lowered
        or ("not found" in lowered and "exec" in lowered)
    )


def _mysql_exec(
    container,
    statement: str,
    *,
    password: str | None = None,
    platform: str = "mysql",
    username: str = "root",
    protocol: str = "socket",
    host: str = "",
    port: int = 3306,
    exec_user: str | int | None = None,
) -> tuple[bool, str]:
    """Execute SQL using the client shipped by the target database image.

    Missing clients and transient server-startup transport errors are retried
    or fail over to the compatible executable. SQL/authentication errors are
    returned immediately so credential reconciliation cannot mask real failures.
    """
    import time

    env = {"MYSQL_PWD": password} if password else None
    last_output = ""

    for executable in _mysql_client_candidates(platform):
        for attempt in range(4):
            try:
                command = [
                    executable,
                    f"-u{username}",
                    f"--protocol={protocol}",
                ]
                if host:
                    command.extend(["--host", host])
                if port and str(protocol).strip().lower() == "tcp":
                    command.extend(["--port", str(int(port))])
                command.extend([
                    "--batch",
                    "--skip-column-names",
                    "-e",
                    statement,
                ])

                exec_kwargs = {"environment": env}
                if exec_user is not None:
                    exec_kwargs["user"] = exec_user

                exit_code, output = container.exec_run(
                    command,
                    **exec_kwargs,
                )
            except Exception as exc:
                last_output = str(exc)
                if attempt < 3:
                    time.sleep(0.5)
                    continue
                break

            output_text = (
                output.decode("utf-8", "replace")
                if isinstance(output, (bytes, bytearray))
                else str(output or "")
            )
            last_output = output_text.strip()

            if int(exit_code) == 0:
                return True, last_output

            if _mysql_cli_missing(last_output):
                break

            lowered = last_output.lower()
            transient_transport = any(
                marker in lowered
                for marker in (
                    "error 2002",
                    "error 2003",
                    "(115)",
                    "can't connect to server",
                    "connection refused",
                    "connection timed out",
                    "operation now in progress",
                )
            )
            if transient_transport and attempt < 3:
                time.sleep(0.5)
                continue

            return False, last_output

    return False, last_output


def _mysql_sql_transport_probe(
    container,
    *,
    platform: str,
    password: str = "",
    username: str = "root",
) -> tuple[bool, bool, str]:
    """Probe a real SQL connection.

    Returns (server_reachable, authenticated, output). Authentication failures
    such as 1045 prove that the server is reachable and accepting SQL
    connections, while transport errors such as 2002/115 indicate startup or
    socket/connectivity is still converging.
    """
    ok, output = _mysql_exec(
        container,
        "SELECT 1;",
        password=password,
        platform=platform,
        username=username,
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )
    if ok:
        return True, True, output

    lowered = str(output or "").lower()
    reachable = not any(
        marker in lowered
        for marker in (
            "error 2002",
            "error 2003",
            "(115)",
            "can't connect to server",
            "connection refused",
            "connection timed out",
            "operation now in progress",
        )
    )
    return reachable, False, output


def _mysql_ping_with_password(
    container,
    password: str,
    *,
    platform: str = "mysql",
) -> bool:
    ready, _output, _admin = _mysql_admin_ping(
        container,
        platform=platform,
        password=password,
    )
    return ready



def _mysql_password_auth_clause(platform: str, password_sql: str) -> str:
    """Return password authentication syntax accepted by the target server."""
    if str(platform or "mysql").strip().lower() == "mariadb":
        return f"IDENTIFIED BY '{password_sql}'"
    return (
        "IDENTIFIED WITH mysql_native_password BY "
        f"'{password_sql}'"
    )



# ============================================================================
# MySQL credential reconciliation
# ============================================================================
def _reconcile_mysql_credentials(
    client,
    container_name: str,
    *,
    root_password: str,
    username: str = "",
    platform: str = "mysql",
    user_password: str = "",
    database: str = "",
    container_obj=None,
) -> tuple[bool, str]:

    """
    Reconcile MySQL-compatible credentials against the actual database state.

    Root password validity is always proven over TCP. MariaDB can authenticate
    root through Unix socket credentials, so a successful socket query with
    MYSQL_PWD does not prove that the configured password is actually valid.
    """

    platform = str(platform or "mysql").strip().lower()
    root_password = _clean(root_password)
    username = _clean(username)
    user_password = _clean(user_password) or root_password
    database = _clean(database)

    if not root_password:
        return False, "root password is empty"

    container = container_obj
    if container is None:
        try:
            if swarm_enabled():
                container = SwarmRuntime().primary_task_container(container_name)
                if container is None:
                    return False, "running Swarm task container is not available on the connected manager"
            else:
                container = client.containers.get(container_name)
        except Exception as exc:
            return False, f"container not found: {exc}"

    # ------------------------------------------------------------------------
    # First prove the configured root password over TCP. Do not use a socket
    # login as password proof because MariaDB root may authenticate through
    # unix_socket and ignore the supplied password.
    # ------------------------------------------------------------------------
    root_password_works, root_auth_output = _mysql_exec(
        container,
        "SELECT 1;",
        password=root_password,
        platform=platform,
        username="root",
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )

    if not root_password_works:
        # MariaDB 10.4+ / 11 may authenticate root@localhost through the
        # unix_socket plugin. In that case a passworded socket login can
        # appear successful without proving the password. Bootstrap MariaDB
        # through an explicit OS-root socket connection instead.
        if platform == "mariadb":
            socket_ok, socket_output = _mysql_exec(
                container,
                "SELECT 1;",
                platform=platform,
                username="root",
                protocol="socket",
                exec_user="root",
            )
            if not socket_ok:
                return False, (
                    "Cannot authenticate to MariaDB root through the privileged "
                    "local socket. "
                    f"TCP authentication output: {root_auth_output[-500:]}; "
                    f"socket authentication output: {socket_output[-500:]}"
                )

            root_q = _mysql_string(root_password)
            root_bootstrap_sql = ";\n".join([
                f"CREATE USER IF NOT EXISTS 'root'@'localhost' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'localhost' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION",
                f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'%' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])
            ok, output = _mysql_exec(
                container,
                root_bootstrap_sql,
                platform=platform,
                username="root",
                protocol="socket",
                exec_user="root",
            )
        else:
            # MySQL images commonly expose root@localhost with password
            # authentication but do not create root@% unless configured with
            # MYSQL_ROOT_HOST. Use the configured password over the local
            # socket as the valid MySQL fallback, then create root@%.
            socket_ok, socket_output = _mysql_exec(
                container,
                "SELECT 1;",
                password=root_password,
                platform=platform,
                username="root",
                protocol="socket",
            )
            if not socket_ok:
                return False, (
                    "Cannot authenticate to MySQL as root. "
                    "The configured root password does not work over TCP or "
                    "the local socket. "
                    f"TCP authentication output: {root_auth_output[-500:]}; "
                    f"socket authentication output: {socket_output[-500:]}"
                )

            root_q = _mysql_string(root_password)
            root_auth = _mysql_password_auth_clause(platform, root_q)
            root_bootstrap_sql = ";\n".join([
                f"ALTER USER 'root'@'localhost' {root_auth}",
                f"CREATE USER IF NOT EXISTS 'root'@'%' {root_auth}",
                f"ALTER USER 'root'@'%' {root_auth}",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])
            ok, output = _mysql_exec(
                container,
                root_bootstrap_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="socket",
            )

        if not ok:
            return False, (
                "Failed to bootstrap root credentials. "
                f"SQL error: {output[-1000:]}"
            )

    else:
        # The password is already valid for a network login. Normalize the
        # managed root accounts over the same TCP path used by verification.
        logger.info(
            "MySQL-compatible root password authenticated over TCP for '%s'; "
            "synchronizing root@localhost and root@%%.",
            container_name,
        )
        root_q = _mysql_string(root_password)
        if platform == "mariadb":
            root_sync_sql = ";\n".join([
                f"CREATE USER IF NOT EXISTS 'root'@'localhost' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'localhost' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION",
                f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'%' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])
        else:
            root_auth = _mysql_password_auth_clause(platform, root_q)
            root_sync_sql = ";\n".join([
                f"ALTER USER 'root'@'localhost' {root_auth}",
                f"CREATE USER IF NOT EXISTS 'root'@'%' {root_auth}",
                f"ALTER USER 'root'@'%' {root_auth}",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])

        ok, output = _mysql_exec(
            container,
            root_sync_sql,
            password=root_password,
            platform=platform,
            username="root",
            protocol="tcp",
            host="127.0.0.1",
            port=3306,
        )
        if not ok:
            return False, (
                "Failed while synchronizing root accounts. "
                f"SQL error: {output[-1000:]}"
            )

    # =========================================================================
    # Application user
    # =========================================================================

    if username:

        if username.lower() == "root":
            return False, (
                "Application username 'root' is not allowed. "
                "Use a separate application user."
            )

        username_q = _mysql_string(username)
        password_q = _mysql_string(user_password)
        user_auth = _mysql_password_auth_clause(platform, password_q)

        # --------------------------------------------------------------------
        # Create user if missing using the platform-compatible password authentication method.
        # --------------------------------------------------------------------
        # Create credentials for both '%' (network connections from other
        # containers) and 'localhost' (local tooling). Application
        # verification below deliberately uses TCP to prove the network user
        # credentials that the dependent service will actually use.
        for host in ("%", "localhost"):
            create_user_sql = (
                f"CREATE USER IF NOT EXISTS "
                f"'{username_q}'@'{host}' "
                f"{user_auth}"
            )
            ok, output = _mysql_exec(
                container,
                create_user_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )
            if not ok:
                return False, (
                    f"Failed to create MySQL user '{username}'@'{host}'. "
                    f"SQL error: {output[-1000:]}"
                )

            alter_user_sql = (
                f"ALTER USER "
                f"'{username_q}'@'{host}' "
                f"{user_auth}"
            )
            ok, output = _mysql_exec(
                container,
                alter_user_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )
            if not ok:
                return False, (
                    f"Failed to update password for MySQL user "
                    f"'{username}'@'{host}'. "
                    f"SQL error: {output[-1000:]}"
                )

        # --------------------------------------------------------------------
        # Database
        # --------------------------------------------------------------------

        if database:

            database_q = _mysql_identifier(database)

            create_database_sql = (
                f"CREATE DATABASE IF NOT EXISTS `{database_q}`"
            )

            ok, output = _mysql_exec(
                container,
                create_database_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )

            if not ok:
                return False, (
                    f"Failed to create database '{database}'. "
                    f"SQL error: {output[-1000:]}"
                )

            # ----------------------------------------------------------------
            # Grant
            # ----------------------------------------------------------------

            for host in ("%", "localhost"):
                grant_sql = (
                    f"GRANT ALL PRIVILEGES "
                    f"ON `{database_q}`.* "
                    f"TO '{username_q}'@'{host}'"
                )
                ok, output = _mysql_exec(
                    container,
                    grant_sql,
                    password=root_password,
                    platform=platform,
                    username="root",
                    protocol="tcp",
                    host="127.0.0.1",
                    port=3306,
                )
                if not ok:
                    return False, (
                        f"Failed to grant database '{database}' "
                        f"to user '{username}'@'{host}'. "
                        f"SQL error: {output[-1000:]}"
                    )

        # --------------------------------------------------------------------
        # Flush
        # --------------------------------------------------------------------

        ok, output = _mysql_exec(
            container,
            "FLUSH PRIVILEGES",
            password=root_password,
            platform=platform,
            username="root",
            protocol="tcp",
            host="127.0.0.1",
            port=3306,
        )

        if not ok:
            return False, (
                "Failed to flush MySQL privileges. "
                f"SQL error: {output[-1000:]}"
            )

    # =========================================================================
    # Final root verification
    # =========================================================================

    final_root_ok, final_root_output = _mysql_exec(
        container,
        "SELECT 1;",
        password=root_password,
        platform=platform,
        username="root",
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )
    if not final_root_ok:
        return False, (
            "Final root password verification failed. "
            f"SQL error: {final_root_output[-1000:]}"
        )

    # =========================================================================
    # Verify application user
    # =========================================================================

    if username:

        try:
            verify_sql = "SELECT CURRENT_USER();"
            ok, output_text = _mysql_exec(
                container,
                verify_sql,
                password=user_password,
                platform=platform,
                username=username,
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )
            if not ok:
                return False, (
                    f"MySQL user '{username}' was configured but "
                    f"credential verification failed. "
                    f"SQL output: {output_text[-1000:]}"
                )


        except Exception as exc:
            return False, (
                f"MySQL application user verification failed: {exc}"
            )

    return True, (
        "MySQL credentials successfully reconciled. "
        "Root password, application user, database and privileges "
        "were applied and verified."
    )


# ============================================================================
# DB Deployer
# ============================================================================

def _registered_volume_for_service(source: str, service_id: str | None):
    """Resolve a named Docker volume to the exclusive Django registry owner."""
    if not service_id:
        raise DeploymentError(
            f"Persistent database volume '{source}' requires a service owner.",
            stage="volume_creation",
            code="VOLUME_OWNER_REQUIRED",
        )
    from services.models import Volume
    for row in Volume.objects.filter(service_id=service_id):
        if row.get_docker_volume_name() == source:
            return row
    raise DeploymentError(
        f"Database volume '{source}' is not registered for service {service_id}; refusing unaccounted storage.",
        stage="volume_creation",
        code="VOLUME_REGISTRY_MISMATCH",
        user_message="The database persistent volume is not registered with this service.",
        details={"volume": source, "service_id": str(service_id), "capacity_mode": "LOGICAL_ONLY"},
    )


def _volume_docker_identity_kwargs(row, *, deployment_id=None) -> dict[str, str]:
    service = getattr(row, "service", None)
    source_config = dict(getattr(service, "source_config", {}) or {})
    return {
        "service_id": str(getattr(row, "service_id", "") or ""),
        "volume_id": str(row.pk),
        "user_id": str(row.user_id),
        **({"application_id": str(source_config["application_instance"])} if source_config.get("application_instance") else {}),
        **({"deployment_id": str(deployment_id)} if deployment_id else {}),
    }


def _emit_volume_usage_warnings(log, volume_rows: dict[str, Any]):
    """Emit one deployment warning/error per named persistent volume."""
    from deployments.core.volume_storage import (
        USAGE_WARNING,
        USAGE_CRITICAL,
        USAGE_UNKNOWN,
        inspect_volumes_usage,
        usage_details,
    )
    try:
        client = Client().client
    except Exception as exc:
        log.warning(
            "volume_creation",
            "Volume storage usage could not be measured; usage is unknown.",
            progress=44,
            details={"usage_state": USAGE_UNKNOWN, "capacity_mode": "UNKNOWN", "usage_available": False, "exception_type": type(exc).__name__, "error": str(exc)},
        )
        return
    usage_by_name = inspect_volumes_usage(
        client,
        [(source, int(row.size_mb)) for source, row in volume_rows.items()],
    )
    for source, row in volume_rows.items():
        usage = usage_by_name[source]
        details = usage_details(usage)
        if usage.usage_state == USAGE_WARNING:
            log.warning(
                "volume_creation",
                f"Volume '{source}' is {usage.usage_percent:.1f}% full ({details['used_mb']} MiB of {details['declared_mb']} MiB). The volume is approaching its configured capacity.",
                progress=44, details=details,
            )
        elif usage.usage_state == USAGE_CRITICAL:
            log.error(
                "volume_creation",
                f"Volume '{source}' is at or above its declared capacity ({usage.usage_percent:.1f}%). Physical enforcement is not active for storage mode {usage.capacity_mode}.",
                progress=44, details=details,
            )
        elif usage.usage_state == USAGE_UNKNOWN:
            log.warning(
                "volume_creation",
                f"Could not measure storage usage for volume '{source}'; usage is unknown.",
                progress=44, details=details,
            )

class DBDeployer:

    def _deploy_swarm_database(
        self,
        *,
        service_id: str,
        container_name: str,
        platform: str,
        full_image: str,
        environment: dict[str, str],
        command: Any,
        networks: list[str],
        volume_binds: dict[str, dict],
        target_port: int | None,
        published_port: int | None,
        host_port: int | None,
        cfg: dict[str, Any],
        force_reinit: bool,
        deployment_id: str | None,
        log,
        registry_volume_rows: dict[str, Any],
        cancel_check: Callable[[], bool] | None = None,
        ownership_check: Callable[[], bool] | None = None,
    ) -> DBDeployResult:
        runtime = SwarmRuntime()
        replicas = _resolve_db_replicas(cfg)
        labels = {
            "managed-by": "django-paas-deployer",
            "passdeployer.service": str(service_id),
            "passdeployer.deployment": str(deployment_id or ""),
            "passdeployer.process": "database",
            "passdeployer.process.type": "database",
            "platform": platform,
            "platform-type": "DB",
        }

        # Ready App database services participate in the same private
        # application network as their dependent application services.
        # Preserve the catalog identity labels so SwarmRuntime can expose the
        # logical service key (for example "mariadb") as a network alias.
        application_id = _clean(
            cfg.get("application_instance") or cfg.get("application_id")
        )
        application_service = _clean(
            cfg.get("catalog_service_key") or cfg.get("service_key")
        ).lower()
        if application_id:
            labels["application.id"] = application_id
        if application_service:
            labels["application.service"] = application_service

        # Runtime mutation must be recoverable if database-specific readiness
        # or credential reconciliation fails after the Swarm service was changed.
        # Capture whether a previous managed service existed before mutation so
        # cleanup never deletes a healthy pre-existing DB runtime.
        try:
            observed_runtime = runtime.inspect_service(container_name)
            preexisting_runtime = observed_runtime is not None
            if preexisting_runtime:
                observed_labels = dict(getattr(observed_runtime, "labels", {}) or {})
                if not runtime.is_owned_service_labels(
                    observed_labels,
                    str(service_id),
                ):
                    return DBDeployResult(
                        success=False,
                        message="Refusing to replace an existing Swarm service that cannot be proven to belong to this database Service.",
                        container_name=container_name,
                        platform=platform,
                        error="swarm_resource_ownership_unknown",
                        details={"service_id": str(service_id), "runtime_labels": observed_labels, "ownership_verified": False},
                    )
        except DeploymentError as exc:
            log.error("swarm_inspection", str(exc), progress=100)
            return DBDeployResult(
                success=False,
                message=getattr(exc, "user_message", None) or str(exc),
                container_name=container_name,
                platform=platform,
                error=str(exc),
                details=getattr(exc, "details", {}) or {},
            )

        def recover_runtime(reason: str) -> dict[str, Any]:
            operation = getattr(runtime, "_last_apply_operation", None)
            operation = operation if isinstance(operation, dict) else {}
            mutation_confirmed = bool(
                runtime_mutated or operation.get("mutation_succeeded")
            )
            details: dict[str, Any] = {
                "runtime_recovery_attempted": mutation_confirmed,
                "runtime_preexisting": preexisting_runtime,
                "runtime_mutation_confirmed": mutation_confirmed,
                "runtime_recovery_reason": reason,
            }
            # Docker may return a manager deadline after an API call without
            # confirming whether the mutation was committed. Never rollback
            # or remove an unconfirmed resource; leave it for reconciliation.
            if not mutation_confirmed:
                details["runtime_recovery_skipped"] = True
                return details
            try:
                if preexisting_runtime:
                    rolled_back = bool(runtime.rollback_service(container_name, service_id=str(service_id)))
                    details["runtime_rolled_back"] = rolled_back
                    details["runtime_removed"] = False
                else:
                    runtime.remove(container_name, service_id=str(service_id))
                    details["runtime_rolled_back"] = False
                    details["runtime_removed"] = True
            except Exception as recovery_exc:
                details["runtime_recovery_failed"] = True
                details["runtime_recovery_error"] = str(recovery_exc)
            return details

        def checkpoint(stage: str) -> None:
            try:
                _db_execution_checkpoint(
                    cancel_check=cancel_check,
                    ownership_check=ownership_check,
                    stage=stage,
                )
            except DeploymentCancelled as exc:
                recovery = recover_runtime(f"cancelled:{stage}") if runtime_mutated else {}
                exc.details = {**dict(exc.details or {}), **recovery}
                raise
            except StaleDeploymentWorkerError:
                # Losing the fencing token forbids further runtime mutation.
                raise

        runtime_mutated = False
        checkpoint("database_before_apply")

        if force_reinit:
            # Never remove a node-local database volume while a Swarm task may
            # still hold it. Drain the owned process group before destructive I/O.
            if preexisting_runtime:
                try:
                    drained = runtime.drain_service_group(
                        str(service_id), timeout=float(cfg.get("stop_timeout") or 60)
                    )
                except DeploymentError as exc:
                    return DBDeployResult(
                        success=False,
                        message=f"Database runtime could not be safely drained before force reinitialization: {exc}",
                        container_name=container_name,
                        platform=platform,
                        error=str(exc),
                        details={"force_reinit": True, "volume_wipe_skipped": True},
                    )
                if not drained:
                    return DBDeployResult(
                        success=False,
                        message="Database tasks did not stop; persistent volumes were not wiped.",
                        container_name=container_name,
                        platform=platform,
                        error="database_task_drain_timeout",
                        details={"force_reinit": True, "volume_wipe_skipped": True},
                    )
            checkpoint("database_before_force_reinit")
            for source in list(volume_binds):
                if str(source).startswith("/"):
                    continue
                try:
                    registry_row = registry_volume_rows[str(source)]
                    DockerVolume(
                        name=str(source),
                        size_mb=int(registry_row.size_mb),
                        driver="local",
                        require_managed=True,
                        **_volume_docker_identity_kwargs(registry_row, deployment_id=deployment_id),
                    ).remove()
                    DockerVolume(
                        name=str(source),
                        size_mb=int(registry_row.size_mb),
                        driver="local",
                        require_managed=False,
                        **_volume_docker_identity_kwargs(registry_row, deployment_id=deployment_id),
                    ).ensure()
                    log.info(
                        "volume_creation",
                        f"Recreated database volume '{source}' for force reinitialization.",
                        progress=28,
                        details={
                            "volume": str(source),
                            "declared_mb": int(registry_row.size_mb),
                            "capacity_mode": "LOGICAL_ONLY",
                        },
                    )
                except Exception as exc:
                    return DBDeployResult(
                        success=False,
                        message=f"Failed to reinitialize database volume '{source}': {exc}",
                        container_name=container_name,
                        platform=platform,
                        error=str(exc),
                    )

        try:
            checkpoint("database_apply")
            state = runtime.apply_external_image_service(
                name=container_name,
                image_ref=full_image,
                environment=environment,
                command=command,
                networks=networks,
                volumes=[
                    {
                        "source": source,
                        "target": spec.get("bind"),
                        "mode": spec.get("mode", "rw"),
                    }
                    for source, spec in volume_binds.items()
                ],
                target_port=target_port,
                published_port=host_port,
                protocol="tcp",
                resources={
                    "cpu": cfg.get("max_cpu"),
                    "memory_mb": cfg.get("max_ram"),
                },
                labels=labels,
                replicas=replicas,
            )
            runtime_mutated = True
            checkpoint("database_runtime_applied")
        except (DeploymentCancelled, StaleDeploymentWorkerError):
            raise
        except DeploymentError as exc:
            recovery = recover_runtime("swarm_apply")
            log.error(
                "swarm_create",
                str(exc),
                progress=100,
                details=recovery,
            )
            return DBDeployResult(
                success=False,
                message=getattr(exc, "user_message", None) or str(exc),
                container_name=container_name,
                platform=platform,
                error=str(exc),
                details={
                    **(getattr(exc, "details", {}) or {}),
                    **recovery,
                },
            )

        if platform in {"mysql", "mariadb"}:
            root_password = _clean(
                environment.get("MYSQL_ROOT_PASSWORD")
                or environment.get("MARIADB_ROOT_PASSWORD")
            )
            deadline = time.monotonic() + 180
            container = None
            last_error = ""
            while time.monotonic() < deadline:
                checkpoint("database_sql_readiness")
                try:
                    container = runtime.primary_task_container(container_name)
                    if container is not None:
                        admin_ready, probe_output, admin_executable = _mysql_admin_ping(
                            container,
                            platform=platform,
                            password=root_password,
                        )
                        if admin_ready:
                            transport_ready, authenticated, sql_output = _mysql_sql_transport_probe(
                                container,
                                platform=platform,
                                password=root_password,
                                username="root",
                            )
                            if transport_ready:
                                # The server is accepting real SQL connections.
                                # Authentication may still be rejected (1045),
                                # which is a credential-state issue handled by
                                # _reconcile_mysql_credentials, not a readiness
                                # failure.
                                break
                            last_error = sql_output or "SQL transport is not ready yet."
                        else:
                            last_error = probe_output or (
                                f"No compatible admin ping client was found for {platform}."
                                if admin_executable is None
                                else f"{admin_executable} ping failed."
                            )
                except Exception as exc:
                    last_error = str(exc)
                time.sleep(1)
            else:
                recovery = recover_runtime("sql_readiness_timeout")
                return DBDeployResult(
                    success=False,
                    message=(
                        f"{platform.upper()} did not become SQL-ready in the Docker Swarm task within 180 seconds. "
                        f"Last probe: {last_error[-1000:]}"
                    ),
                    container_name=container_name,
                    platform=platform,
                    error=last_error,
                    details={
                        "runtime": "docker-swarm",
                        "service": container_name,
                        **recovery,
                    },
                )


            if container is None:
                recovery = recover_runtime("db_task_container_unavailable")
                return DBDeployResult(
                    success=False,
                    message="The running MySQL Swarm task container is not accessible from the connected manager.",
                    container_name=container_name,
                    platform=platform,
                    error="missing_local_task_container",
                    details={
                        "runtime": "docker-swarm",
                        "service": container_name,
                        **recovery,
                    },
                )

            username = _clean(cfg.get("username"))
            user_password = _clean(cfg.get("password")) or root_password
            database = _clean(
                cfg.get("database")
                or environment.get("MYSQL_DATABASE")
                or environment.get("MARIADB_DATABASE")
            )
            checkpoint("database_before_credentials")
            ok, credential_message = _reconcile_mysql_credentials(
                runtime.client,
                container_name,
                root_password=root_password,
                username=username,
                platform=platform,
                user_password=user_password,
                database=database,
                container_obj=container,
            )
            checkpoint("database_after_credentials")
            if not ok:
                recovery = recover_runtime("credential_reconciliation")
                return DBDeployResult(
                    success=False,
                    message=f"MySQL credential reconciliation failed: {credential_message}",
                    container_name=container_name,
                    platform=platform,
                    error=credential_message,
                    details={
                        "runtime": "docker-swarm",
                        **recovery,
                    },
                )

        log.info(
            "deployment_completed",
            f"Database '{platform}' deployed successfully on Docker Swarm.",
            progress=100,
            details={
                "runtime": "docker-swarm",
                "platform": platform,
                "image": full_image,
                "container_port": target_port,
                "host_port": host_port,
                "publish_port": bool(host_port),
                "replicas": state.replicas_running,
            },
        )
        return DBDeployResult(
            success=True,
            message=f"Database '{platform}' deployed successfully on Docker Swarm.",
            container_name=container_name,
            platform=platform,
            port=host_port or target_port,
            details={
                "runtime": "docker-swarm",
                "image": full_image,
                "container_port": target_port,
                "host_port": host_port,
                "publish_port": bool(host_port),
                "service_id": state.service_id,
                "replicas": state.replicas_running,
            },
        )

    def deploy(
        self,
        *,
        container_name: str,
        platform: str,
        cfg: dict[str, Any],
        event_sink=None,
        deployment_id: str | None = None,
        service_id: str | None = None,
        force_reinit: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        ownership_check: Callable[[], bool] | None = None,
    ) -> DBDeployResult:

        from deployments.core.deployment_logger import DeploymentLogger

        log = DeploymentLogger(
            deployment_id=deployment_id,
            sink=event_sink,
        )

        # ====================================================================
        # 1. Validate
        # ====================================================================

        _db_execution_checkpoint(
            cancel_check=cancel_check,
            ownership_check=ownership_check,
            stage="database_validation",
        )
        errors = validate_db_config(
            platform,
            cfg,
        )

        if errors:

            message = (
                "DB config validation failed: "
                + "; ".join(errors)
            )

            log.error(
                "validation",
                message,
                progress=100,
                details={"errors": errors},
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=message,
                details={"errors": errors},
            )

        log.info(
            "validation",
            f"Config validated for '{platform}'.",
            progress=5,
        )

        # ====================================================================
        # 2. Image
        # ====================================================================

        base_image = _DB_IMAGES.get(platform)

        if not base_image:

            message = (
                f"Unsupported DB platform '{platform}'."
            )

            log.error(
                "image_pull",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=message,
            )

        if base_image.startswith(
            (
                "ghcr.io",
                "mcr.",
                "quay.",
            )
        ):
            full_image = base_image
        else:
            full_image = (
                f"{MIRROR_DOCKER}/{base_image}"
            )

        # ====================================================================
        # 3. Docker client
        # ====================================================================

        try:

            client = Client()()

        except Exception as exc:

            message = (
                f"Failed to create Docker client: {exc}"
            )

            log.error(
                "docker_client",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=str(exc),
            )

        # ====================================================================
        # 4. Pull image
        # ====================================================================

        log.info(
            "image_pull",
            f"Pulling image '{full_image}'.",
            progress=10,
        )

        try:

            repo, separator, tag = full_image.rpartition(":")

            if not separator:
                repo = full_image
                tag = "latest"

            client.images.pull(
                repo,
                tag=tag,
            )

        except (
            APIError,
            docker.errors.DockerException,
        ) as exc:

            message, details = _format_image_pull_failure(full_image, exc)
            log.error(
                "image_pull",
                message,
                progress=100,
                details=details,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=str(exc),
                details=details,
            )

        log.info(
            "image_pull",
            f"Image '{full_image}' ready.",
            progress=25,
        )

        # ====================================================================
        # 5. Normalize MySQL credentials
        # ====================================================================

        if platform in (
            "mysql",
            "mariadb",
        ):

            cfg = dict(cfg)

            if not _clean(
                cfg.get("root_password")
            ):

                cfg["root_password"] = _clean(
                    cfg.get("password")
                )

        # ====================================================================
        # 6. Environment
        # ====================================================================

        try:

            environment = _ENV_BUILDERS[
                platform
            ](cfg)

        except DeploymentError as exc:

            message = getattr(
                exc,
                "message",
                str(exc),
            )

            log.error(
                "validation",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=message,
            )

        # ====================================================================
        # Extra environment
        # ====================================================================

        protected_env_keys = {
            "MYSQL_ROOT_PASSWORD",
            "MYSQL_PASSWORD",
            "MYSQL_USER",
            "MYSQL_DATABASE",

            "MARIADB_ROOT_PASSWORD",
            "MARIADB_PASSWORD",
            "MARIADB_USER",
            "MARIADB_DATABASE",

            "POSTGRES_PASSWORD",
            "POSTGRES_USER",
            "POSTGRES_DB",

            "MONGO_INITDB_ROOT_USERNAME",
            "MONGO_INITDB_ROOT_PASSWORD",
            "MONGO_INITDB_DATABASE",

            "ORACLE_PASSWORD",
            "ORACLE_PWD",

            "REDIS_PASSWORD",

            "MYSQL_ALLOW_EMPTY_PASSWORD",
            "MYSQL_RANDOM_ROOT_PASSWORD",
            "MARIADB_ALLOW_EMPTY_PASSWORD",
        }

        extra_env = cfg.get("env") or {}

        if isinstance(extra_env, dict):

            for key, value in extra_env.items():

                key = str(key)

                if key.upper() in protected_env_keys:
                    continue

                environment[key] = str(value)

        # ====================================================================
        # Final MySQL safety
        # ====================================================================

        if platform in (
            "mysql",
            "mariadb",
        ):

            root_password = _clean(
                environment.get(
                    "MYSQL_ROOT_PASSWORD"
                )
                or environment.get(
                    "MARIADB_ROOT_PASSWORD"
                )
            )

            if not root_password:

                message = (
                    "Refusing to start MySQL/MariaDB because "
                    "root password is empty."
                )

                log.error(
                    "validation",
                    message,
                    progress=100,
                )

                return DBDeployResult(
                    success=False,
                    message=message,
                    container_name=container_name,
                    platform=platform,
                    error=message,
                )

            environment.pop(
                "MYSQL_ALLOW_EMPTY_PASSWORD",
                None,
            )

            environment.pop(
                "MYSQL_RANDOM_ROOT_PASSWORD",
                None,
            )

            environment.pop(
                "MARIADB_ALLOW_EMPTY_PASSWORD",
                None,
            )

        # ====================================================================
        # Redis command
        # ====================================================================

        command = None

        if platform == "redis":

            redis_password = _clean(
                cfg.get("password")
            )

            if redis_password:

                command = [
                    "redis-server",
                    "--requirepass",
                    redis_password,
                ]

        # ====================================================================
        # 7. Ports
        # ====================================================================

        container_port = _DEFAULT_PORTS.get(
            platform
        )

        publish_port = _safe_bool(
            cfg.get("publish_port")
        )

        host_port = None

        if publish_port and container_port:

            host_port = (
                cfg.get("port")
                or container_port
            )

        exposed_ports: dict[str, dict] = {}

        if container_port:

            exposed_ports = {
                f"{container_port}/tcp": {}
            }

        port_bindings: dict[str, list[dict]] = {}

        if (
            publish_port
            and container_port
            and host_port
        ):

            port_bindings = {
                f"{container_port}/tcp": [
                    {
                        "HostPort": str(
                            host_port
                        )
                    }
                ]
            }

        # ====================================================================
        # 8. Networks
        # ====================================================================

        networks: list[str] = []

        for network in cfg.get("networks") or []:
            if isinstance(network, str):
                name = network
            elif isinstance(network, dict):
                name = network.get("name")
            else:
                name = ""

            if name:
                safe_name = validate_docker_name(str(name), field="network_name")
                if safe_name not in networks:
                    networks.append(safe_name)

        # Swarm services require overlay networks. Route network creation
        # through SwarmRuntime so DB deployments cannot accidentally create a
        # bridge network while the rest of the platform is Swarm-first.
        if swarm_enabled():
            try:
                swarm_runtime = SwarmRuntime(client)
                swarm_runtime.assert_active()
                for network_name in networks:
                    swarm_runtime.ensure_network(network_name, attachable=True)
            except DeploymentError:
                raise
        else:
            for network_name in networks:
                try:
                    client.networks.get(network_name)
                except NotFound:
                    try:
                        validate_docker_name(network_name, field="network_name")
                        client.networks.create(
                            network_name,
                            driver="bridge",
                            internal=True,
                            attachable=True,
                            check_duplicate=True,
                            labels={"managed-by": "django-paas-deployer"},
                        )
                    except (
                        APIError,
                        docker.errors.DockerException,
                    ) as exc:
                        logger.warning(
                            "Could not create network '%s': %s",
                            network_name,
                            exc,
                        )

        networking_config = None

        if networks:
            endpoints = {
                network_name:
                    client.api.create_endpoint_config()
                for network_name in networks
            }

            networking_config = client.api.create_networking_config(endpoints)

        # ====================================================================
        # 9. Volumes
        # ====================================================================

        volume_binds: dict[str, dict] = {}
        registry_volume_rows: dict[str, Any] = {}

        for volume in cfg.get("volumes") or []:
            if not isinstance(volume, dict):
                continue
            source = str(volume.get("source") or volume.get("name") or "")
            target = str(volume.get("target") or volume.get("bind") or "")
            mode = volume.get("mode", "rw")
            if not source or not target:
                continue

            if source.startswith("/"):
                source = validate_bind_source(source)
            else:
                registry_row = _registered_volume_for_service(source, service_id)
                registry_volume_rows[source] = registry_row
                DockerVolume(
                    name=source,
                    size_mb=int(registry_row.size_mb),
                    driver="local",
                    require_managed=True,
                    **_volume_docker_identity_kwargs(registry_row, deployment_id=deployment_id),
                ).ensure()

            volume_binds[source] = {"bind": target, "mode": mode}

        _emit_volume_usage_warnings(log, registry_volume_rows)
        if swarm_enabled():
            return self._deploy_swarm_database(
                service_id=str(service_id or ""),
                container_name=container_name,
                platform=platform,
                full_image=full_image,
                environment=environment,
                command=command,
                networks=networks,
                volume_binds=volume_binds,
                target_port=container_port,
                published_port=host_port,
                host_port=host_port,
                cfg=cfg,
                force_reinit=force_reinit,
                deployment_id=deployment_id,
                log=log,
                registry_volume_rows=registry_volume_rows,
                cancel_check=cancel_check,
                ownership_check=ownership_check,
            )

        # ====================================================================
        # 10. Remove old container FIRST
        # ====================================================================
        # MUST happen before force_reinit volume wipe.  Yanking a volume
        # from under a still-running container makes the container exit;
        # the monitor can then delete the replacement during readiness wait.

        log.info(
            "container_replacement",
            "Removing existing container if present.",
            progress=35,
        )

        try:

            old_container = client.containers.get(
                container_name
            )

            old_container.reload()
            _assert_database_container_identity(
                old_container,
                container_name=container_name,
                platform=platform,
                service_id=service_id,
            )

            if old_container.status == "running":

                old_container.stop(
                    timeout=10
                )

            old_container.remove(
                force=True
            )

        except NotFound:
            pass

        except (
            APIError,
            docker.errors.DockerException,
        ) as exc:

            message = (
                f"Failed to remove existing "
                f"container: {exc}"
            )

            log.error(
                "container_replacement",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=str(exc),
            )

        # ====================================================================
        # 11. force_reinit (safe — no container holds the volume)
        if force_reinit:
            for source in list(volume_binds):
                if source.startswith("/"):
                    continue
                try:
                    registry_row = registry_volume_rows[str(source)]
                    DockerVolume(
                        name=str(source),
                        size_mb=int(registry_row.size_mb),
                        driver="local",
                        require_managed=True,
                        **_volume_docker_identity_kwargs(registry_row, deployment_id=deployment_id),
                    ).remove()
                    DockerVolume(
                        name=str(source),
                        size_mb=int(registry_row.size_mb),
                        driver="local",
                        require_managed=False,
                        **_volume_docker_identity_kwargs(registry_row, deployment_id=deployment_id),
                    ).ensure()
                    log.info(
                        "volume_creation",
                        f"Recreated volume '{source}' for force reinitialization.",
                        progress=30,
                        details={
                            "volume": str(source),
                            "declared_mb": int(registry_row.size_mb),
                            "capacity_mode": "LOGICAL_ONLY",
                        },
                    )
                except Exception as exc:
                    return DBDeployResult(
                        success=False,
                        message=f"Failed to reinitialize database volume '{source}': {exc}",
                        container_name=container_name,
                        platform=platform,
                        error=str(exc),
                    )
        # 12. tmpfs
        # ====================================================================

        tmpfs = {
            "/tmp": (
                "rw,noexec,nosuid,size=64m"
            ),
            "/var/tmp": (
                "rw,noexec,nosuid,size=32m"
            ),
        }

        if platform in (
            "mysql",
            "mariadb",
        ):

            tmpfs[
                "/var/run/mysqld"
            ] = (
                "rw,noexec,nosuid,size=8m"
            )

        elif platform == "postgresql":

            tmpfs[
                "/var/run/postgresql"
            ] = (
                "rw,noexec,nosuid,size=8m"
            )

        # ====================================================================
        # 13. Host config
        # ====================================================================

        host_config_kwargs: dict[str, Any] = {
            "binds": volume_binds or None,
            "port_bindings": (
                port_bindings or None
            ),
            "read_only": False,
            "tmpfs": tmpfs,
            "init": True,
            "restart_policy": {
                "Name": "unless-stopped"
            },
        }

        max_cpu = cfg.get("max_cpu")

        if max_cpu is not None:

            try:

                cpu = float(max_cpu)

                if cpu > 0:

                    host_config_kwargs[
                        "nano_cpus"
                    ] = int(
                        cpu * 1_000_000_000
                    )

            except (
                TypeError,
                ValueError,
            ):
                pass

        max_ram = cfg.get("max_ram")

        if max_ram is not None:

            try:

                ram_mb = int(max_ram)

                if ram_mb > 0:

                    memory = (
                        ram_mb
                        * 1024
                        * 1024
                    )

                    host_config_kwargs[
                        "mem_limit"
                    ] = memory

                    host_config_kwargs[
                        "memswap_limit"
                    ] = memory

            except (
                TypeError,
                ValueError,
            ):
                pass

        # ====================================================================
        # Host config fallback
        # ====================================================================

        # Resource limits are mandatory plan policy. Compatibility fallback may
        # remove optional swap/tmpfs controls, but never CPU or memory limits.
        fallback_configs = [
            host_config_kwargs,
            {
                k: v
                for k, v in host_config_kwargs.items()
                if k != "memswap_limit"
            },
            {
                k: v
                for k, v in host_config_kwargs.items()
                if k not in {"memswap_limit", "tmpfs"}
            },
        ]

        host_config = None
        last_error = None

        for candidate in fallback_configs:

            try:

                host_config = (
                    client.api.create_host_config(
                        **candidate
                    )
                )

                break

            except (
                TypeError,
                APIError,
                docker.errors.DockerException,
            ) as exc:

                last_error = exc

        if host_config is None:

            message = (
                "Failed to build Docker host config. "
                f"Last error: {last_error}"
            )

            log.error(
                "container_creation",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=str(last_error),
            )

        # ====================================================================
        # 14. Create container
        # ====================================================================

        log.info(
            "container_creation",
            f"Creating '{container_name}'.",
            progress=60,
        )

        try:

            response = client.api.create_container(
                name=container_name,
                image=full_image,
                environment=environment,
                host_config=host_config,
                networking_config=networking_config,
                ports=(
                    list(exposed_ports.keys())
                    or None
                ),
                command=command,

                # Keep these for compatibility with MySQL versions that
                # exhibit daemon detection problems around stdin.
                tty=True,
                stdin_open=True,

                labels={
                    "managed-by": "django-paas-deployer",
                    "platform": platform,
                    "platform-type": "DB",
                    **(
                        {
                            "service.id": str(service_id),
                            "passdeployer.service": str(service_id),
                        }
                        if service_id
                        else {}
                    ),
                    **(
                        {
                            "deployment.id": str(deployment_id),
                            "passdeployer.deployment": str(deployment_id),
                        }
                        if deployment_id
                        else {}
                    ),
                    **(
                        {"passdeployer.test_run": str(cfg["passdeployer.test_run"])}
                        if cfg.get("passdeployer.test_run")
                        else {}
                    ),
                },
            )

            container_id = (
                response.get("Id")
                or response.get("id")
            )

            if not container_id:

                raise RuntimeError(
                    "Docker returned no container ID."
                )

        except (
            APIError,
            docker.errors.DockerException,
            RuntimeError,
        ) as exc:

            message = (
                f"Failed to create DB container: {exc}"
            )

            log.error(
                "container_creation",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=str(exc),
            )

        # ====================================================================
        # 15. Start
        # ====================================================================

        log.info(
            "container_startup",
            "Starting database container.",
            progress=75,
        )

        try:

            client.api.start(
                container_id
            )

        except (
            APIError,
            docker.errors.DockerException,
        ) as exc:

            message = (
                f"Failed to start DB container: {exc}"
            )

            log.error(
                "container_startup",
                message,
                progress=100,
            )

            return DBDeployResult(
                success=False,
                message=message,
                container_name=container_name,
                platform=platform,
                error=str(exc),
            )

        # ====================================================================
        # 16. MySQL special handling
        # ====================================================================

        if platform in (
            "mysql",
            "mariadb",
        ):

            # Root password from the env we built (canonical).
            root_password = _clean(
                environment.get(
                    "MYSQL_ROOT_PASSWORD"
                )
                or environment.get(
                    "MARIADB_ROOT_PASSWORD"
                )
            )

            # App credentials ALWAYS from cfg — never from env.
            # We deliberately do not put MYSQL_USER/MYSQL_PASSWORD in env
            # so the entrypoint cannot create a half-configured user.
            # _reconcile_mysql_credentials owns all app-user / DB work.
            username = _clean(cfg.get("username"))
            user_password = (
                _clean(cfg.get("password"))
                or root_password
            )
            database = _clean(
                cfg.get("database")
                or environment.get("MYSQL_DATABASE")
                or environment.get("MARIADB_DATABASE")
            )

            # ----------------------------------------------------------------
            # Wait for real MySQL readiness
            # ----------------------------------------------------------------

            log.info(
                "health_check",
                "Waiting for MySQL/MariaDB server to become ready.",
                progress=85,
            )

            ready, ready_details = (
                _mysql_wait_until_ready(
                    client,
                    container_name,
                    timeout=180,
                    root_password=root_password,
                    platform=platform,
                    cancel_check=cancel_check,
                    ownership_check=ownership_check,
                )
            )

            if not ready:

                log_tail = ""

                try:

                    container = client.containers.get(
                        container_name
                    )

                    raw = container.logs(
                        tail=100
                    )

                    log_tail = (
                        raw.decode(
                            "utf-8",
                            "replace",
                        )
                        if isinstance(raw, bytes)
                        else str(raw or "")
                    )

                except Exception:
                    pass

                message = (
                    f"{platform.upper()} did not become ready within 180 seconds.\n\n"
                    f"Readiness details:\n{ready_details[-1500:]}\n\n"
                    f"Container logs:\n{log_tail[-3000:]}"
                )

                log.error(
                    "health_check",
                    message,
                    progress=100,
                )

                return DBDeployResult(
                    success=False,
                    message=message,
                    container_name=container_name,
                    platform=platform,
                    error=message,
                    details={
                        "logs": log_tail[-3000:],
                    },
                )

            # ----------------------------------------------------------------
            # THIS IS THE IMPORTANT PART
            #
            # We now reconcile credentials against the existing database.
            #
            # This works even if the volume already existed before this
            # deployment.
            # ----------------------------------------------------------------

            log.info(
                "credentials",
                "Reconciling MySQL credentials "
                "against existing database state.",
                progress=90,
            )

            ok, credential_message = (
                _reconcile_mysql_credentials(
                    client,
                    container_name,
                    root_password=root_password,
                    username=username,
                    platform=platform,
                    user_password=user_password,
                    database=database,
                )
            )

            if not ok:

                message = (
                    "MySQL credential reconciliation failed: "
                    f"{credential_message}"
                )

                log.error(
                    "credentials",
                    message,
                    progress=100,
                )

                return DBDeployResult(
                    success=False,
                    message=message,
                    container_name=container_name,
                    platform=platform,
                    error=message,
                    details={
                        "credential_error":
                            credential_message,
                    },
                )

            log.info(
                "credentials",
                "MySQL credentials verified and synchronized.",
                progress=95,
            )

        # ====================================================================
        # 17. Other DB readiness
        # ====================================================================

        else:

            health_timeout = {
                "postgresql": 60,
                "mongodb": 60,
                "redis": 30,
                "oracle": 120,
            }.get(
                platform,
                60,
            )

            deadline = (
                time.monotonic()
                + health_timeout
            )

            running = False

            while time.monotonic() < deadline:

                try:

                    container = client.containers.get(
                        container_name
                    )

                    container.reload()

                    if container.status == "running":

                        running = True
                        break

                    if container.status in {
                        "dead",
                        "exited",
                    }:

                        break

                except Exception:
                    pass

                time.sleep(1)

            if not running:

                log_tail = ""

                try:

                    container = client.containers.get(
                        container_name
                    )

                    raw = container.logs(
                        tail=80
                    )

                    log_tail = (
                        raw.decode(
                            "utf-8",
                            "replace",
                        )
                        if isinstance(raw, bytes)
                        else str(raw or "")
                    )

                except Exception:
                    pass

                message = (
                    f"{platform} container did not become running.\n"
                    f"Logs:\n{log_tail[-3000:]}"
                )

                log.error(
                    "health_check",
                    message,
                    progress=100,
                )

                return DBDeployResult(
                    success=False,
                    message=message,
                    container_name=container_name,
                    platform=platform,
                    error=message,
                    details={
                        "logs": log_tail[-3000:],
                    },
                )

        # ====================================================================
        # 18. Final status
        # ====================================================================

        host_port_result = (
            int(host_port)
            if host_port
            else None
        )

        log.info(
            "deployment_completed",
            f"Database '{platform}' deployed successfully.",
            progress=100,
            details={
                "platform": platform,
                "image": full_image,
                "container_port": container_port,
                "host_port": host_port_result,
                "publish_port":
                    bool(host_port_result),
            },
        )

        return DBDeployResult(
            success=True,
            message=(
                f"Database '{platform}' deployed successfully."
            ),
            container_name=container_name,
            platform=platform,
            port=(
                host_port_result
                or container_port
            ),
            details={
                "image": full_image,
                "container_port": container_port,
                "host_port": host_port_result,
                "publish_port":
                    bool(host_port_result),
            },
        )

    # =========================================================================
    # Remove
    # =========================================================================

    def remove(
        self,
        container_name: str,
        *,
        service_id: str | None = None,
    ) -> bool:
        owner_id = str(service_id or "").strip()
        if not owner_id:
            raise DeploymentError(
                f"Refusing to remove database container '{container_name}' without a Service owner identity.",
                stage="container_ownership",
                code="DATABASE_SERVICE_OWNER_REQUIRED",
                details={"container": container_name},
            )
        _assert_database_service_container_name(
            container_name,
            service_id=owner_id,
        )

        if swarm_enabled():
            try:
                # Resolve the managed Swarm Service by its canonical name.
                SwarmRuntime().remove(
                    container_name,
                    service_id=owner_id,
                )
                logger.info("DB Swarm service '%s' removed.", container_name)
                return True
            except docker.errors.NotFound:
                return False
            except (APIError, docker.errors.DockerException) as exc:
                raise DeploymentError(
                    f"Failed to remove DB Swarm service '{container_name}'.",
                    stage="container_removal",
                    details={"error": str(exc)},
                ) from exc

        try:

            client = Client()()

            container = client.containers.get(
                container_name
            )

            container.reload()
            _assert_database_container_identity(
                container,
                container_name=container_name,
                service_id=owner_id,
            )

            if container.status == "running":

                container.stop(
                    timeout=10
                )

            container.remove(
                force=True
            )

            logger.info(
                "DB container '%s' removed.",
                container_name,
            )

            return True

        except NotFound:

            return False

        except (
            APIError,
            docker.errors.DockerException,
        ) as exc:

            raise DeploymentError(
                f"Failed to remove DB container "
                f"'{container_name}'.",
                stage="container_removal",
                details={
                    "error": str(exc)
                },
            ) from exc
