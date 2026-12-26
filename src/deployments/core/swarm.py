"""Docker Swarm runtime backend for PassDeployer.

Dockerfiles remain build inputs. Runtime execution is driven by a
Compose/Stack-shaped specification applied through the Docker Engine API.
The supported replica states are 0 (stopped) and 1-8 (running).
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Callable, Iterable, Mapping
import shlex

import docker
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from deployments.common.exceptions import (
    DeploymentError,
    FailureCertainty,
    FailureDomain,
    Retryability,
)
from deployments.core.manager.client_manager import get_docker_client
from deployments.core.routing import public_http_endpoints
from deployments.runtime.execution_contract import (
    RuntimeExecutionContract,
    validate_swarm_contract,
    worker_provenance,
)
from deployments.core.swarm_components.cleanup import SwarmCleanup
from deployments.core.swarm_components.diagnostics import SwarmDiagnostics
from deployments.core.swarm_components.lifecycle import SwarmLifecycle
from deployments.core.swarm_components.networking import SwarmNetworking
from deployments.core.swarm_components.image_operations import (
    SwarmImageOperations,
    _namespace,
    _registry,
    _service_image_name,
)
from deployments.core.swarm_components.readiness import SwarmReadiness
from deployments.core.swarm_components.service_manager import (
    SwarmServiceManager,
    _external_service_matches,
    _is_swarm_deadline_error,
)
from deployments.core.swarm_components.statistics import (
    _container_stats_sample as _swarm_container_stats_sample,
    _cpu_percent as _swarm_cpu_percent,
    _memory_percent as _swarm_memory_percent,
    service_stats as _swarm_service_stats,
)
from deployments.core.swarm_components.task_inspector import (
    SwarmServiceState,
    SwarmTaskInspector,
    SwarmTaskState,
)
from deployments.core.swarm_compiler import (
    _env_list,
    _duration_seconds,
    _healthcheck_spec,
    _mount_strings,
    _placement_constraints,
    _resource_spec,
    _service_labels,
    _validate_service_name,
    _validate_replicas,
    compile_compose_service,
    compose_yaml,
)

logger = logging.getLogger(__name__)


















def _uses_gunicorn_runtime(contract: RuntimeExecutionContract) -> bool:
    """Detect Gunicorn in the effective executable contract, including shell commands."""
    candidates = (
        *contract.image_entrypoint,
        *contract.image_cmd,
        *(contract.command or ()),
        *contract.args,
    )
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])gunicorn(?=$|[\s;&|])", re.IGNORECASE)
    return any(pattern.search(str(item)) for item in candidates)


def _command(value: Any) -> list[str] | None:
    if value in (None, "", []):
        return None
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return ["/bin/sh", "-lc", str(value)]


def _args(value: Any) -> list[str] | None:
    """Tokenize an effective command for use as Swarm Args to an image ENTRYPOINT."""
    if value in (None, "", []):
        return None
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    import shlex
    return shlex.split(str(value))





















from deployments.core.swarm_components.processes import _process_resource_limits


class SwarmRuntime:
    """Create/update/remove the real Docker Swarm services."""

    def __init__(self, client=None):
        self.client = client or get_docker_client()
        self._last_apply_operation: dict[str, Any] | None = None
        self._last_apply_recovery: dict[str, Any] = {}

    @property
    def cleanup(self) -> SwarmCleanup:
        collaborator = getattr(self, "_cleanup", None)
        if collaborator is None:
            collaborator = SwarmCleanup(getattr(self, "client", None), self.service_names_for_service, remove_service=self.remove)
            self._cleanup = collaborator
        return collaborator

    @property
    def diagnostics(self) -> SwarmDiagnostics:
        collaborator = getattr(self, "_diagnostics", None)
        if collaborator is None:
            collaborator = SwarmDiagnostics(getattr(self, "client", None))
            self._diagnostics = collaborator
        return collaborator

    @property
    def readiness(self) -> SwarmReadiness:
        collaborator = getattr(self, "_readiness", None)
        if collaborator is None:
            collaborator = SwarmReadiness()
            self._readiness = collaborator
        return collaborator

    @property
    def image_operations(self) -> SwarmImageOperations:
        collaborator = getattr(self, "_image_operations", None)
        if collaborator is None:
            collaborator = SwarmImageOperations(
                getattr(self, "client", None),
                local_manager_node_id=self._local_manager_node_id,
            )
            self._image_operations = collaborator
        return collaborator

    @property
    def task_inspector(self) -> SwarmTaskInspector:
        collaborator = getattr(self, "_task_inspector", None)
        if collaborator is None:
            collaborator = SwarmTaskInspector(getattr(self, "client", None))
            self._task_inspector = collaborator
        return collaborator

    @property
    def networking(self) -> SwarmNetworking:
        collaborator = getattr(self, "_networking", None)
        if collaborator is None:
            collaborator = SwarmNetworking(
                getattr(self, "client", None),
                assert_active=self.assert_active,
                assert_service_owned=self._assert_service_owned,
                ensure_network=self.ensure_network,
            )
            self._networking = collaborator
        return collaborator

    # Compatibility facade: keep the pre-component SwarmRuntime method
    # surface available to existing callers and test adapters.
    def _local_manager_node_id(self) -> str | None:
        return self.image_operations._local_manager_node_id()

    def prepare_image(self, local_image_ref: str, service_name: str, tag: str) -> str:
        return self.image_operations.prepare_image(local_image_ref, service_name, tag)

    def _validate_image_artifact(
        self,
        image_ref: str,
        *,
        contract: RuntimeExecutionContract,
        provenance: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.image_operations._validate_image_artifact(
            image_ref, contract=contract, provenance=provenance
        )

    def _apply_local_volume_pin(self, config, constraints: list[str]) -> list[str]:
        return self.image_operations._apply_local_volume_pin(config, constraints)

    def _container_health_status(self, container_id: str) -> str | None:
        return self.task_inspector._container_health_status(container_id)

    def _task_states(
        self,
        service,
        *,
        inspect_missing_health: bool = False,
    ) -> tuple[SwarmTaskState, ...]:
        return self.task_inspector._task_states(
            service, inspect_missing_health=inspect_missing_health
        )

    def inspect_service(self, name: str) -> SwarmServiceState | None:
        return self.task_inspector.inspect_service(name)

    def _service_logs_for_failure(self, name: str, *, tail: int = 200) -> str:
        return self.diagnostics._service_logs_for_failure(name, tail=tail)

    def _task_logs_for_failure(self, task: SwarmTaskState, *, tail: int = 200) -> str:
        return self.diagnostics._task_logs_for_failure(task, tail=tail)

    def _task_container_diagnostics(self, task: SwarmTaskState) -> dict[str, Any]:
        return self.diagnostics._task_container_diagnostics(task)

    def _service_container_spec(self, name: str) -> dict[str, Any]:
        return self.diagnostics._service_container_spec(name)

    def _runtime_contract_failure(
        self,
        name: str,
        *,
        contract: RuntimeExecutionContract | None,
        expected_image: str | None,
        provenance: Mapping[str, Any] | None = None,
    ) -> DeploymentError | None:
        return self.diagnostics._runtime_contract_failure(
            name,
            contract=contract,
            expected_image=expected_image,
            provenance=provenance,
        )

    def _startup_process_failure(
        self,
        *,
        service_name: str,
        task_id: str,
        exit_code: int | None,
        task_diagnostics: Mapping[str, Any],
        service_logs: str,
        expected_image: str | None,
        task_error: str = "",
        task_message: str = "",
        task_logs: str = "",
        provenance: Mapping[str, Any] | None = None,
    ) -> DeploymentError | None:
        return self.diagnostics._startup_process_failure(
            service_name=service_name,
            task_id=task_id,
            exit_code=exit_code,
            task_diagnostics=task_diagnostics,
            service_logs=service_logs,
            expected_image=expected_image,
            task_error=task_error,
            task_message=task_message,
            task_logs=task_logs,
            provenance=provenance,
        )

    def assert_active(self) -> dict[str, Any]:
        try:
            info = self.client.info()
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Cannot inspect the Docker daemon: {exc}",
                stage="swarm_validation",
                code="DOCKER_UNAVAILABLE",
                recoverable=True,
            ) from exc
        swarm = info.get("Swarm") or {}
        if str(swarm.get("LocalNodeState") or "").lower() != "active":
            raise DeploymentError(
                "The connected Docker daemon is not an active Swarm node.",
                stage="swarm_validation",
                code="SWARM_NOT_ACTIVE",
                user_message="Initialize or join Docker Swarm on the Docker manager used by PassDeployer.",
            )
        if not bool(swarm.get("ControlAvailable")):
            raise DeploymentError(
                "The connected Docker node is not a Swarm manager.",
                stage="swarm_validation",
                code="SWARM_NOT_MANAGER",
                user_message="PassDeployer must connect to a Docker Swarm manager.",
            )
        return swarm

    def reconcile_public_routing(self, *, service_name: str, service_id: str | None = None, endpoints: Iterable[Any], networks: Iterable[str] = ()) -> bool:
        return self.networking.reconcile_public_routing(
            service_name=service_name, service_id=service_id, endpoints=endpoints, networks=networks,
        )
    def ensure_network(
        self,
        name: str,
        *,
        attachable: bool = True,
        internal: bool | None = None,
        labels: Mapping[str, Any] | None = None,
    ) -> str:
        return self.networking.ensure_network(
            name, attachable=attachable, internal=internal, labels=labels,
        )

    def wait_ready(
        self,
        name: str,
        *,
        timeout: float = 60.0,
        expected_image: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        expected_runtime_contract: RuntimeExecutionContract | None = None,
        provenance: Mapping[str, Any] | None = None,
    ) -> SwarmServiceState:
        return self.readiness.wait_ready(
            name,
            timeout=timeout,
            expected_image=expected_image,
            cancel_check=cancel_check,
            expected_runtime_contract=expected_runtime_contract,
            provenance=provenance,
            client=self.client,
            inspect_service=self.inspect_service,
            diagnostics=self.diagnostics,
            monotonic=time.monotonic,
            sleep=time.sleep,
        )

    @property
    def process_orchestrator(self):
        collaborator = getattr(self, "_process_orchestrator", None)
        if collaborator is None:
            from deployments.core.swarm_components.processes import SwarmProcessOrchestrator
            collaborator = SwarmProcessOrchestrator(self)
            self._process_orchestrator = collaborator
        return collaborator

    def apply_processes(
        self,
        config,
        *,
        image_ref: str,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        prepared_image_ref: str | None = None,
    ) -> dict[str, SwarmServiceState]:
        return self.process_orchestrator.apply_processes(
            config,
            image_ref=image_ref,
            operation_key=operation_key,
            cancel_check=cancel_check,
            prepared_image_ref=prepared_image_ref,
        )

    def scale_service(
        self,
        name: str,
        replicas: int,
        *,
        timeout: float = 180.0,
        service_id: str | None = None,
    ) -> SwarmServiceState:
        return self._lifecycle().scale_service(
            name, replicas, timeout=timeout, service_id=service_id
        )

    def rollback_service(self, name: str, *, service_id: str | None = None) -> bool:
        return self._lifecycle().rollback_service(name, service_id=service_id)

    def stop(
        self,
        name: str,
        *,
        service_id: str | None = None,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        return self._lifecycle().stop(
            name,
            service_id=service_id,
            operation_key=operation_key,
            cancel_check=cancel_check,
        )

    def wait_service_group_stopped(
        self,
        service_id: str,
        *,
        timeout: float = 30.0,
    ) -> bool:
        return self._lifecycle().wait_service_group_stopped(service_id, timeout=timeout)

    def drain_service_group(self, service_id: str, *, timeout: float = 60.0) -> bool:
        return self._lifecycle().drain_service_group(service_id, timeout=timeout)

    def restart_service_group(
        self,
        service_id: str,
        *,
        timeout: float = 60.0,
    ) -> dict[str, SwarmServiceState]:
        return self._lifecycle().restart_service_group(service_id, timeout=timeout)

    def stop_service_group(self, service_id: str) -> None:
        return self._lifecycle().stop_service_group(service_id)

    def inspect_group(
        self,
        service_id: str,
        *,
        names: list[str] | None = None,
    ) -> dict[str, SwarmServiceState]:
        return self._lifecycle().inspect_group(service_id, names=names)

    def _lifecycle(self) -> SwarmLifecycle:
        return SwarmLifecycle(
            getattr(self, "client", None),
            assert_active=self.assert_active,
            assert_service_owned=self._assert_service_owned,
            inspect_service=self.inspect_service,
            wait_ready=self.wait_ready,
            service_names_for_service=self.service_names_for_service,
        )

    def service_names_for_service(self, service_id: str) -> list[str]:
        expected = str(service_id or "").strip()
        if not expected:
            return []
        candidates: dict[str, Any] = {}
        try:
            # Prefer the deterministic identity derived from the live Service
            # row. A Docker service-name filter discovers the web service and
            # all process suffixes, including legacy services whose ownership
            # labels exist only on ContainerSpec rather than service Spec.
            from services.models import Service as ServiceModel

            service_row = ServiceModel.objects.filter(pk=expected).first()
            expected_name = (
                service_row.get_docker_service_name()
                if service_row is not None
                else ""
            )

            if expected_name:
                named_services = self.client.services.list(
                    filters={"name": expected_name}
                )
                for service in named_services:
                    candidate_name = str(getattr(service, "name", "") or "")
                    if not (
                        candidate_name == expected_name
                        or candidate_name.startswith(expected_name + "-")
                    ):
                        continue
                    labels = self._managed_service_labels(service)
                    if not self.is_owned_service_labels(labels, expected):
                        raise DeploymentError(
                            "A Swarm service matches this Service's deterministic runtime name, "
                            "but its PassDeployer ownership labels are missing or inconsistent.",
                            stage="swarm_ownership",
                            code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
                            user_message=(
                                "The existing Swarm runtime cannot be safely removed because "
                                "its ownership labels are missing or inconsistent."
                            ),
                            details={
                                "service": candidate_name,
                                "service_id": expected,
                                "managed_by": labels.get("managed-by"),
                                "runtime_service_id": (
                                    labels.get("passdeployer.service")
                                    or labels.get("service.id")
                                    or labels.get("io.passdeployer.service")
                                ),
                                "ownership_verified": False,
                            },
                        )
                    identity = str(
                        getattr(service, "id", "") or candidate_name
                    )
                    if identity:
                        candidates[identity] = service

            # A database row may outlive a runtime created under an older
            # naming convention. Fall back to exact owner-label discovery only
            # when the deterministic name found no current resources.
            if not candidates:
                for label_name in (
                    "passdeployer.service",
                    "service.id",
                    "io.passdeployer.service",
                ):
                    services = self.client.services.list(
                        filters={"label": f"{label_name}={expected}"}
                    )
                    for service in services:
                        identity = str(
                            getattr(service, "id", "")
                            or getattr(service, "name", "")
                        )
                        if identity:
                            candidates[identity] = service

            names = []
            for service in candidates.values():
                labels = self._managed_service_labels(service)
                if not self.is_owned_service_labels(labels, expected):
                    raise DeploymentError(
                        f"Refusing to manage Swarm service {getattr(service, 'name', '')!r}: "
                        "its ownership labels do not match this Service.",
                        stage="swarm_ownership",
                        code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
                        user_message=(
                            "The existing Swarm runtime cannot be safely changed because "
                            "its ownership cannot be verified."
                        ),
                        details={
                            "service": str(getattr(service, "name", "") or ""),
                            "service_id": expected,
                            "managed_by": labels.get("managed-by"),
                            "runtime_service_id": (
                                labels.get("passdeployer.service")
                                or labels.get("service.id")
                                or labels.get("io.passdeployer.service")
                            ),
                            "ownership_verified": False,
                        },
                    )
                names.append(str(service.name))
            return sorted(set(names))
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to enumerate Swarm services for service {service_id!r}.",
                stage="swarm_inspection",
                code="SWARM_GROUP_INSPECTION_UNKNOWN",
                recoverable=True,
                details={
                    "service_id": expected,
                    "inspection": "UNKNOWN",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            ) from exc






    def _service_manager(self) -> SwarmServiceManager:
        return SwarmServiceManager(
            getattr(self, "client", None),
            assert_active=self.assert_active,
            apply_local_volume_pin=self._apply_local_volume_pin,
            assert_service_owned=self._assert_service_owned,
            cleanup_stopped_task_containers=self.cleanup_stopped_task_containers,
            compile_service=compile_compose_service,
            ensure_network=self.ensure_network,
            inspect_service=self.inspect_service,
            managed_service_labels=self._managed_service_labels,
            prepare_image=self.prepare_image,
            service_logs_for_failure=self._service_logs_for_failure,
            validate_image_artifact=self._validate_image_artifact,
            wait_ready=self.wait_ready,
        )

    def _create_kwargs(self, config, *, image_ref: str, compose_spec: dict[str, Any]):
        return self._service_manager()._create_kwargs(
            config,
            image_ref=image_ref,
            compose_spec=compose_spec,
        )

    def apply(
        self,
        config,
        *,
        image_ref: str,
        replicas: int = 1,
        operation_key: str | None = None,
        prepared_image_ref: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        wait_for_ready: bool = True,
    ) -> SwarmServiceState:
        manager = self._service_manager()
        try:
            return manager.apply(
                config,
                image_ref=image_ref,
                replicas=replicas,
                operation_key=operation_key,
                prepared_image_ref=prepared_image_ref,
                cancel_check=cancel_check,
                wait_for_ready=wait_for_ready,
            )
        finally:
            self._last_apply_operation = manager._last_apply_operation

    def apply_external_image_service(
        self,
        *,
        name: str,
        image_ref: str,
        environment: dict[str, Any] | None = None,
        command: Any = None,
        networks: Iterable[str] = (),
        volumes: Iterable[dict[str, Any]] = (),
        target_port: int | None = None,
        published_port: int | None = None,
        protocol: str = "tcp",
        resources: dict[str, Any] | None = None,
        labels: dict[str, str] | None = None,
        placement_constraints: Iterable[str] = (),
        healthcheck: dict[str, Any] | None = None,
        replicas: int = 1,
        update_order: str = "stop-first",
    ) -> SwarmServiceState:
        manager = self._service_manager()
        try:
            return manager.apply_external_image_service(
                name=name,
                image_ref=image_ref,
                environment=environment,
                command=command,
                networks=networks,
                volumes=volumes,
                target_port=target_port,
                published_port=published_port,
                protocol=protocol,
                resources=resources,
                labels=labels,
                placement_constraints=placement_constraints,
                healthcheck=healthcheck,
                replicas=replicas,
                update_order=update_order,
            )
        finally:
            self._last_apply_operation = manager._last_apply_operation

    @staticmethod
    def _managed_service_labels(service) -> dict[str, str]:
        return SwarmCleanup._managed_service_labels(service)

    @staticmethod
    def is_owned_service_labels(labels: Mapping[str, Any] | None, service_id: str) -> bool:
        return SwarmCleanup.is_owned_service_labels(labels, service_id)

    def _assert_service_owned(
        self,
        service,
        *,
        service_id: str | None = None,
    ) -> None:
        return self.cleanup._assert_service_owned(service, service_id=service_id)

    def cleanup_stale_process_services(
        self,
        *,
        service_id: str,
        desired_service_names: Iterable[str],
    ) -> list[str]:
        return self.cleanup.cleanup_stale_process_services(
            service_id=service_id,
            desired_service_names=desired_service_names,
        )

    def cleanup_legacy_containers(self, *, service_id: str) -> int:
        return self.cleanup.cleanup_legacy_containers(service_id=service_id)

    def cleanup_stopped_task_containers(
        self,
        service_id: str,
        *,
        min_age_seconds: float = 300.0,
    ) -> dict[str, int]:
        return self.cleanup.cleanup_stopped_task_containers(
            service_id,
            min_age_seconds=min_age_seconds,
        )

    def remove_service_group(self, service_id: str, *, timeout: float = 60.0) -> None:
        return self.cleanup.remove_service_group(service_id, timeout=timeout)

    def remove(
        self,
        name: str,
        *,
        service_id: str | None = None,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        return self.cleanup.remove(
            name,
            service_id=service_id,
            operation_key=operation_key,
            cancel_check=cancel_check,
        )


    def primary_task_container(self, name: str):
        """Return the locally accessible running container from the inspected task snapshot.

        Reuse the same unfiltered task observation as inspect_service. A
        second Service.tasks(filters=...) request can return a different task
        set while Swarm is replacing a task, causing callers to observe a
        running replica but fail to locate its container.
        """
        state = self.inspect_service(name)
        if state is None:
            return None

        local_node_id = str(
            ((self.client.info() or {}).get("Swarm") or {}).get("NodeID") or ""
        )
        service_id = str(getattr(state, "service_id", "") or "").strip()
        service_name = str(getattr(state, "name", "") or "").strip()
        for task in state.tasks:
            if (
                str(getattr(task, "state", "") or "").strip().lower() != "running"
                or str(getattr(task, "desired_state", "") or "").strip().lower() != "running"
            ):
                continue
            task_id = str(getattr(task, "task_id", "") or "").strip()
            task_node_id = str(getattr(task, "node_id", "") or "").strip()
            if task_node_id and local_node_id and task_node_id != local_node_id:
                continue

            # A ContainerID carried by a running, desired task is authoritative.
            # Do not reject it solely because the local container state projection
            # is briefly behind the Swarm task state.
            container_id = str(getattr(task, "container_id", "") or "").strip()
            if container_id:
                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                    local_status = str(getattr(container, "status", "") or "").strip().lower()
                    if local_status not in {"exited", "dead", "removing"}:
                        return container
                except docker.errors.NotFound:
                    pass

            # ContainerStatus.ContainerID can be missing while the manager has
            # already counted a desired task as running. Discover only local
            # containers with exact Swarm service identity; try immutable task
            # ID first, then service ID, then deterministic service name.
            filters = []
            if task_id:
                filters.append({"label": f"com.docker.swarm.task.id={task_id}"})
            if service_id:
                filters.append({"label": f"com.docker.swarm.service.id={service_id}"})
            if service_name:
                filters.append({"label": f"com.docker.swarm.service.name={service_name}"})

            seen_container_ids: set[str] = set()
            for container_filter in filters:
                try:
                    candidates = self.client.containers.list(all=True, filters=container_filter)
                except docker.errors.DockerException:
                    continue
                for container in candidates:
                    container_key = str(getattr(container, "id", "") or "")
                    if container_key and container_key in seen_container_ids:
                        continue
                    if container_key:
                        seen_container_ids.add(container_key)
                    try:
                        container.reload()
                        labels = dict(getattr(container, "labels", None) or {})
                        candidate_service_id = str(labels.get("com.docker.swarm.service.id") or "")
                        candidate_service_name = str(labels.get("com.docker.swarm.service.name") or "")
                        if candidate_service_id and candidate_service_id != service_id:
                            continue
                        if candidate_service_name and candidate_service_name != service_name:
                            continue
                        if not candidate_service_id and candidate_service_name != service_name:
                            continue
                        candidate_task_id = str(labels.get("com.docker.swarm.task.id") or "")
                        if task_id and candidate_task_id and candidate_task_id != task_id:
                            continue
                        candidate_node_id = str(labels.get("com.docker.swarm.node.id") or "")
                        if task_node_id and candidate_node_id and candidate_node_id != task_node_id:
                            continue
                        local_status = str(getattr(container, "status", "") or "").strip().lower()
                        if local_status not in {"exited", "dead", "removing"}:
                            return container
                    except docker.errors.NotFound:
                        continue
        return None





    @staticmethod
    def _container_stats_sample(container) -> dict[str, Any]:
        return _swarm_container_stats_sample(container)

    @staticmethod
    def _cpu_percent(
        first: dict[str, Any],
        second: dict[str, Any],
        *,
        cpu_limit_cores: float | None = None,
    ) -> float | None:
        return _swarm_cpu_percent(
            first,
            second,
            cpu_limit_cores=cpu_limit_cores,
        )

    @staticmethod
    def _memory_percent(
        sample: dict[str, Any],
        *,
        memory_limit_bytes: float | None = None,
    ) -> float | None:
        return _swarm_memory_percent(
            sample,
            memory_limit_bytes=memory_limit_bytes,
        )

    def service_stats(self, name: str) -> dict[str, Any]:
        return _swarm_service_stats(
            name,
            inspect_service=self.inspect_service,
            primary_task_container=self.primary_task_container,
            container_stats_sample=self._container_stats_sample,
            cpu_percent=self._cpu_percent,
            memory_percent=self._memory_percent,
        )

    def service_logs(self, name: str, *, tail: int | str = 200):
        """Read logs through Docker for local drivers or PostgreSQL for Fluent Bit."""
        try:
            service = self.client.services.get(_validate_service_name(name))
        except docker.errors.NotFound:
            return b""
        try:
            try:
                limit = max(1, min(int(tail), 1000))
            except (TypeError, ValueError):
                limit = 200
            # Docker SDK service objects normally expose attrs, but keep
            # the log API usable with lightweight adapters and partially
            # materialized service objects that only implement logs().
            attrs = getattr(service, "attrs", None) or {}
            task_template = attrs.get("Spec", {}).get("TaskTemplate") or {}
            driver = (task_template.get("LogDriver") or {}).get("Name") or ""
            if str(driver).lower() == "fluentd":
                return self._service_logs_for_failure(name, tail=limit).encode(
                    "utf-8", "replace"
                )

            raw = service.logs(
                stdout=True, stderr=True, timestamps=True, tail=tail, stream=False
            )
        except docker.errors.NotFound:
            return b""
        except Exception:
            # A logging driver may not expose the Engine logs API. The
            # PostgreSQL fallback remains the canonical source for managed apps.
            try:
                return self._service_logs_for_failure(
                    name,
                    tail=limit,
                ).encode("utf-8", "replace")
            except Exception:
                return b""

        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw)

        chunks: list[bytes] = []
        try:
            for chunk in raw:
                if isinstance(chunk, (bytes, bytearray)):
                    chunks.append(bytes(chunk))
                elif chunk:
                    chunks.append(str(chunk).encode("utf-8", "replace"))
        except TypeError:
            chunks.append(str(raw).encode("utf-8", "replace"))
        return b"".join(chunks)


def sync_swarm_nodes(*, cluster_name: str | None = None) -> dict[str, Any]:
    """Synchronize Swarm node facts and declarative admin settings."""
    from deploy.models import SwarmCluster, SwarmNode

    name = str(
        cluster_name
        or getattr(settings, "SWARM_CLUSTER_NAME", "")
        or os.environ.get("SWARM_CLUSTER_NAME", "default")
    ).strip() or "default"
    cluster, _ = SwarmCluster.objects.get_or_create(name=name)
    if not cluster.enabled:
        return {"status": "disabled", "cluster": cluster.name}

    runtime = SwarmRuntime()
    try:
        runtime.assert_active()
        docker_nodes = runtime.client.nodes.list()
    except Exception as exc:
        SwarmCluster.objects.filter(pk=cluster.pk).update(
            last_error=str(exc),
            updated_at=timezone.now(),
        )
        raise

    observed_ids = set()
    now = timezone.now()
    for node in docker_nodes:
        attrs = node.attrs or {}
        spec = attrs.get("Spec") or {}
        status = attrs.get("Status") or {}
        description = attrs.get("Description") or {}
        manager = attrs.get("ManagerStatus") or {}
        docker_id = str(node.id)
        observed_ids.add(docker_id)
        labels = dict(spec.get("Labels") or {})
        row, _ = SwarmNode.objects.get_or_create(
            docker_id=docker_id,
            defaults={
                "cluster": cluster,
                "hostname": str(description.get("Hostname") or node.name),
                "desired_availability": str(spec.get("Availability") or "active"),
                "desired_labels": labels,
            },
        )
        if row.cluster_id != cluster.pk:
            row.cluster_id = cluster.pk
        desired_availability = row.desired_availability or "active"
        desired_labels = dict(row.desired_labels or {})
        if desired_availability not in {"active", "pause", "drain"}:
            desired_availability = "active"
            row.desired_availability = desired_availability

        current_name = str(spec.get("Name") or description.get("Hostname") or node.name)
        current_role = str(spec.get("Role") or "")
        current_availability = str(spec.get("Availability") or "")
        if (
            current_availability != desired_availability
            or labels != desired_labels
        ):
            try:
                node.update(
                    {
                        "Name": current_name,
                        "Role": current_role,
                        "Availability": desired_availability,
                        "Labels": desired_labels,
                    }
                )
                labels = desired_labels
                current_availability = desired_availability
            except Exception as exc:
                row.last_error = str(exc)

        row.hostname = str(description.get("Hostname") or node.name)
        row.role = current_role
        row.observed_availability = current_availability
        row.observed_state = str(status.get("State") or "")
        row.address = str((manager.get("Addr") or "") or ((status.get("Addr") or "")))
        row.labels = labels
        row.cpus = int((description.get("Resources") or {}).get("NanoCPUs") or 0) // 1_000_000_000
        row.memory_bytes = int((description.get("Resources") or {}).get("MemoryBytes") or 0)
        row.manager_reachable = bool(manager.get("Leader") or manager.get("Addr"))
        row.last_synced_at = now
        row.save(update_fields=[
            "cluster", "hostname", "role", "desired_availability",
            "observed_availability", "observed_state", "address", "labels",
            "cpus", "memory_bytes", "manager_reachable", "last_synced_at",
            "last_error", "updated_at",
        ])

    stale = SwarmNode.objects.filter(cluster=cluster).exclude(docker_id__in=observed_ids)
    stale.update(manager_reachable=False, observed_state="missing", last_synced_at=now, updated_at=now)
    SwarmCluster.objects.filter(pk=cluster.pk).update(
        last_synced_at=now,
        last_error="",
        updated_at=now,
    )
    return {
        "status": "ok",
        "cluster": cluster.name,
        "nodes": len(docker_nodes),
        "reachable": sum(1 for node in docker_nodes if (node.attrs or {}).get("Status", {}).get("State") == "ready"),
    }
