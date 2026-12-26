"""
deployments/core/db_deployer.py

Swarm database service deployer for:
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

    1. Starts the Swarm service task.
    2. Waits until mysqld is actually ready in its Swarm task.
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
from deployments.core.swarm import SwarmRuntime
from deployments.common.security import validate_bind_source, validate_docker_name



from deployments.database.configuration import (
    _clean, _DB_IMAGES, DB_PLATFORMS, _DEFAULT_PORTS,
    SENSITIVE_CONFIG_KEYS, MUTABLE_DB_CONFIG_KEYS, validate_db_config,
)
from deployments.database.engines import (
    DatabaseEngineStrategy, ENGINE_STRATEGIES, _ENV_BUILDERS,
    _mysql_env, _postgres_env, _mongo_env, _redis_env, _redis_command, _oracle_env,
)

from deployments.database.execution import _db_execution_checkpoint
from deployments.database.mysql import (
    _mysql_identifier,
    _mysql_string,
    _mysql_is_running,
    _mysql_admin_ping,
    _mysql_logs_show_final_server_without_temp,
    _mysql_wait_until_ready,
    _mysql_client_candidates,
    _mysql_cli_missing,
    _mysql_exec,
    _mysql_sql_transport_probe,
    _mysql_ping_with_password,
    _mysql_password_auth_clause,
    _reconcile_mysql_credentials,
)

logger = logging.getLogger(__name__)





# ============================================================================
# Images
# ============================================================================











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















# ============================================================================
# Validation
# ============================================================================





# ============================================================================
# MySQL readiness
# ============================================================================




































# ============================================================================
# MySQL credential reconciliation
# ============================================================================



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
                update_order="stop-first",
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

        engine_strategy = ENGINE_STRATEGIES.get(platform)
        base_image = engine_strategy.image if engine_strategy is not None else None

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

            environment = engine_strategy.environment(cfg)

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

        command = engine_strategy.command(cfg)

        # ====================================================================
        # 7. Ports
        # ====================================================================

        container_port = engine_strategy.port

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
        swarm_runtime = SwarmRuntime(client)
        swarm_runtime.assert_active()
        for network_name in networks:
            swarm_runtime.ensure_network(network_name, attachable=True)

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
                f"Refusing to remove database service '{container_name}' without a Service owner identity.",
                stage="container_ownership",
                code="DATABASE_SERVICE_OWNER_REQUIRED",
                details={"container": container_name},
            )
        _assert_database_service_container_name(
            container_name,
            service_id=owner_id,
        )

        try:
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
