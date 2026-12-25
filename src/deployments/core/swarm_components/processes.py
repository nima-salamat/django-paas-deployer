"""Apply immutable runtime process graphs as Docker Swarm services."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from deployments.common.exceptions import DeploymentError
from deployments.core.swarm_compiler import _validate_replicas, _validate_service_name
from deployments.core.swarm_components.task_inspector import SwarmServiceState

logger = logging.getLogger(__name__)

def _process_resource_limits(
    plan_limits: dict[str, Any] | None,
    process_limits: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge process resources without allowing a process to exceed its Plan."""
    result = dict(plan_limits or {})
    requested = dict(process_limits or {})

    if "cpu" in requested and result.get("cpu") not in (None, ""):
        try:
            value = float(requested["cpu"])
            ceiling = float(result["cpu"])
        except (TypeError, ValueError) as exc:
            raise DeploymentError(
                "Invalid process CPU resource limit.",
                stage="swarm_validation",
                code="SWARM_INVALID_PROCESS_RESOURCE",
            ) from exc
        if value <= 0 or value > ceiling:
            raise DeploymentError(
                f"Process CPU limit {value!r} exceeds the plan ceiling {ceiling!r}.",
                stage="swarm_validation",
                code="SWARM_PROCESS_CPU_LIMIT_EXCEEDED",
                user_message="A process resource limit exceeds the selected plan's CPU limit.",
            )
        result["cpu"] = value

    if "memory_mb" in requested and result.get("memory_mb") not in (None, ""):
        try:
            value = int(requested["memory_mb"])
            ceiling = int(result["memory_mb"])
        except (TypeError, ValueError) as exc:
            raise DeploymentError(
                "Invalid process memory resource limit.",
                stage="swarm_validation",
                code="SWARM_INVALID_PROCESS_RESOURCE",
            ) from exc
        if value <= 0 or value > ceiling:
            raise DeploymentError(
                f"Process memory limit {value!r}MB exceeds the plan ceiling {ceiling!r}MB.",
                stage="swarm_validation",
                code="SWARM_PROCESS_MEMORY_LIMIT_EXCEEDED",
                user_message="A process resource limit exceeds the selected plan's memory limit.",
            )
        result["memory_mb"] = value

    # Only CPU and memory are consumable by the current Swarm compiler.
    return result




class SwarmProcessOrchestrator:
    """Coordinate process-specific runtime configurations through SwarmRuntime."""

    def __init__(self, runtime) -> None:
        self.runtime = runtime

    def apply_processes(self, config, *, image_ref: str, operation_key: str | None = None, cancel_check: Callable[[], bool] | None = None, prepared_image_ref: str | None = None) -> dict[str, SwarmServiceState]:
        """Apply the ServiceProcess graph as independent Swarm services."""
        runtime = self.runtime
        from dataclasses import replace

        process_specs = list((config.runtime_options or {}).get("processes") or [])
        if not process_specs:
            process_specs = [{
                "name": "web",
                "process_type": "web",
                "command": config.start_command,
                "entrypoint": config.entry_point,
                "enabled": True,
                "environment": {},
            }]

        service_id = str((config.labels or {}).get("service.id") or "").strip()
        preexisting_service_names = (
            set(runtime.service_names_for_service(service_id))
            if service_id
            else set()
        )
        recovery_operations: list[dict[str, Any]] = []
        runtime._last_apply_operation = None

        def build_recovery() -> dict[str, Any]:
            return {
                "service_id": service_id,
                "preexisting_service_names": sorted(preexisting_service_names),
                "operations": [dict(item) for item in recovery_operations],
                "rollback_services": sorted({
                    str(item["name"])
                    for item in recovery_operations
                    if item.get("preexisting") and item.get("mutation_succeeded")
                }),
                "remove_services": sorted({
                    str(item["name"])
                    for item in recovery_operations
                    if not item.get("preexisting") and item.get("mutation_succeeded")
                }),
            }

        runtime._last_apply_recovery = build_recovery()
        runtime.assert_active()
        prepared_ref = prepared_image_ref
        if cancel_check is not None and cancel_check():
            raise DeploymentError("Swarm process application was cancelled.", stage="swarm_apply", code="SWARM_OPERATION_CANCELLED")
        results: dict[str, SwarmServiceState] = {}
        desired_service_names: set[str] = set()
        for raw in process_specs:
            if not isinstance(raw, dict) or raw.get("enabled", True) is False:
                continue
            process_name = str(raw.get("name") or "web").strip().lower()
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9_.-]{0,30})", process_name):
                raise DeploymentError(
                    f"Invalid Swarm process name: {process_name!r}",
                    stage="swarm_validation",
                    code="SWARM_INVALID_PROCESS_NAME",
                )
            docker_name = config.name if process_name == "web" else _validate_service_name(f"{config.name}-{process_name}")
            desired_service_names.add(docker_name)
            process_environment = dict(config.environment or {})
            process_environment.update({str(k): str(v) for k, v in (raw.get("environment") or {}).items()})
            process_resources = _process_resource_limits(
                config.resource_limits,
                raw.get("resources") or {},
            )
            process_metadata = dict(raw.get("metadata") or {})
            process_runtime_options = dict(config.runtime_options or {})
            process_healthcheck = (
                raw.get("healthcheck")
                if "healthcheck" in raw
                else process_runtime_options.get("healthcheck")
            )
            process_runtime_options["healthcheck"] = dict(process_healthcheck or {})
            process_runtime_options["placement_constraints"] = list(
                process_metadata.get("placement_constraints")
                or process_runtime_options.get("placement_constraints")
                or []
            )
            process_contract = raw.get("execution_contract")
            catalog_process = bool(process_runtime_options.get("catalog_managed"))
            if process_contract and not catalog_process:
                process_runtime_options["execution_contract"] = process_contract
                process_runtime_options["execution_contracts"] = {
                    process_name: process_contract,
                }
            else:
                # Catalog executable semantics are reconstructed from the current
                # immutable Dockerfile/process graph. A legacy stored contract may
                # describe an obsolete ENTRYPOINT/CMD and must not reach Docker.
                process_runtime_options.pop("execution_contract", None)
                process_runtime_options.pop("execution_contracts", None)
            process_runtime_options["process_name"] = process_name
            process_endpoints = [
                endpoint for endpoint in (config.endpoints or ())
                if endpoint.process in (None, "", process_name)
            ] if process_name == "web" else [
                endpoint for endpoint in (config.endpoints or ())
                if endpoint.process == process_name
            ]
            # None is a meaningful process value here: for catalog
            # Dockerfiles it explicitly means "use the image-owned ENTRYPOINT".
            # Using raw.get("entrypoint") or config.entry_point resurrects stale
            # Deploy.entry_point compatibility data and overrides the image
            # bootstrap on Swarm. Only fall back to the legacy scalar when the
            # process graph does not contain an entrypoint key at all.
            process_entrypoint = (
                raw.get("entrypoint")
                if "entrypoint" in raw
                else (config.entry_point if process_name == "web" else None)
            )
            process_command = (
                raw.get("command")
                if "command" in raw
                else (config.start_command if process_name == "web" else None)
            )
            process_config = replace(
                config,
                name=docker_name,
                environment=process_environment,
                start_command=process_command,
                entry_point=process_entrypoint,
                endpoints=process_endpoints,
                resource_limits=process_resources,
                runtime_options=process_runtime_options,
                labels={
                    **dict(config.labels or {}),
                    "process.name": process_name,
                    "process.type": str(raw.get("process_type") or "custom"),
                },
            )
            replicas = _validate_replicas(raw.get("replicas") or 1)

            try:
                apply_kwargs = {"image_ref": prepared_ref or image_ref}
                try:
                    import inspect
                    parameters = inspect.signature(runtime.apply).parameters
                except (TypeError, ValueError):
                    parameters = {}
                optional_kwargs = {
                    "replicas": replicas,
                    "operation_key": (
                        f"{operation_key}:process:{process_name}"
                        if operation_key else None
                    ),
                    "cancel_check": cancel_check,
                    "prepared_image_ref": prepared_ref,
                    "wait_for_ready": False,
                }
                for key, value in optional_kwargs.items():
                    if key in parameters and value is not None:
                        apply_kwargs[key] = value
                results[process_name] = runtime.apply(process_config, **apply_kwargs)
                if runtime._last_apply_operation:
                    recovery_operations.append(dict(runtime._last_apply_operation))
                runtime._last_apply_recovery = build_recovery()
            except Exception as exc:
                if runtime._last_apply_operation:
                    recovery_operations.append(dict(runtime._last_apply_operation))
                recovery = build_recovery()
                runtime._last_apply_recovery = recovery
                if isinstance(exc, DeploymentError):
                    exc.details = {**exc.details, "swarm_recovery": recovery}
                raise

        if not results:
            recovery = build_recovery()
            runtime._last_apply_recovery = recovery
            raise DeploymentError(
                "No enabled runtime processes were available for the Swarm deployment.",
                stage="swarm_validation",
                code="SWARM_NO_ENABLED_PROCESSES",
                user_message="The deployment has no enabled runtime process to start.",
                details={"swarm_recovery": recovery},
            )

        stale_service_names = sorted(
            set(runtime.service_names_for_service(service_id)) - desired_service_names
        ) if service_id else []

        # Stale-process deletion is intentionally deferred until after the new
        # revision is activated. Removing an old process before activation would
        # make a later deployment failure unable to restore the previous runtime
        # graph. Cleanup is therefore best-effort and non-fatal after activation.
        recovery = build_recovery()
        recovery["stale_service_names"] = stale_service_names
        runtime._last_apply_recovery = recovery

        if stale_service_names:
            logger.info(
                "Deferring stale Swarm process cleanup until after activation "
                "for service=%s: %s",
                service_id,
                stale_service_names,
            )

        return results
















