"""Swarm task and service observations."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping

import docker

from deployments.common.exceptions import DeploymentError
from deployments.core.swarm_compiler import _validate_service_name

logger = logging.getLogger(__name__)


@dataclass(frozen=True)

class SwarmTaskState:
    task_id: str
    desired_state: str
    state: str
    node_id: str | None
    node_name: str | None
    error: str
    message: str
    image: str | None = None
    container_id: str | None = None
    status_timestamp: str | None = None
    health_status: str | None = None
    exit_code: int | None = None
    memory_limit_bytes: int | None = None
    nano_cpus: int | None = None


@dataclass(frozen=True)

class SwarmServiceState:
    name: str
    service_id: str | None
    replicas_desired: int
    replicas_running: int
    tasks: tuple[SwarmTaskState, ...]
    labels: Mapping[str, str] = field(default_factory=dict)
    service_image: str | None = None
    update_state: str | None = None
    update_message: str | None = None
    restart_condition: str | None = None
    restart_max_attempts: int | None = None
    healthcheck_configured: bool = False



class SwarmTaskInspector:
    """Read Swarm service and task state from the Docker Engine API."""


    def __init__(self, client):
        self.client = client


    def _container_health_status(self, container_id: str) -> str | None:
        """Read health from the container when Swarm TaskStatus omits it.

        Docker Engine versions/API responses do not consistently expose
        ContainerStatus.Health on a Swarm task. The node-local container
        inspection still exposes State.Health.Status when the task is on the
        Engine this client is connected to.
        """
        try:
            container = self.client.containers.get(container_id)
            container.reload()
            attrs = container.attrs or {}
            state = attrs.get("State") or {}
            health = state.get("Health") or {}
            return str(health.get("Status") or "").strip().lower() or None
        except Exception as exc:
            # In a multi-node Swarm, the task can live on a worker that is not
            # the node serving this Docker client. Keep health unknown in that
            # case; do not treat a failed inspection as evidence of health.
            logger.debug(
                "Unable to read container health for Swarm task container=%s: %s",
                container_id,
                exc,
            )
            return None

    def _task_states(
        self,
        service,
        *,
        inspect_missing_health: bool = False,
    ) -> tuple[SwarmTaskState, ...]:
        rows = []
        for task in service.tasks() or ():
            status = task.get("Status") or {}
            container_status = status.get("ContainerStatus") or {}
            container_id = str(container_status.get("ContainerID") or "").strip() or None
            health_status = (
                str((container_status.get("Health") or {}).get("Status") or "")
                .strip()
                .lower()
                or None
            )
            if (
                inspect_missing_health
                and not health_status
                and container_id
                and str(status.get("State") or "").strip().lower() == "running"
                and str(task.get("DesiredState") or "").strip().lower() == "running"
            ):
                health_status = self._container_health_status(container_id)

            task_spec = (task.get("Spec") or {}).get("ContainerSpec") or {}
            task_image = str(task_spec.get("Image") or "").strip() or None
            resource_limits = (
                ((task.get("Spec") or {}).get("Resources") or {}).get("Limits") or {}
            )
            try:
                exit_code = int(container_status.get("ExitCode"))
            except (TypeError, ValueError):
                exit_code = None
            try:
                memory_limit_bytes = int(resource_limits.get("MemoryBytes"))
            except (TypeError, ValueError):
                memory_limit_bytes = None
            try:
                nano_cpus = int(resource_limits.get("NanoCPUs"))
            except (TypeError, ValueError):
                nano_cpus = None
            node_name = None
            node_id = task.get("NodeID")
            if node_id:
                try:
                    node = self.client.nodes.get(node_id)
                    attrs = node.attrs or {}
                    node_name = str((attrs.get("Description") or {}).get("Hostname") or node.name)
                except Exception:
                    pass
            rows.append(
                SwarmTaskState(
                    task_id=str(task.get("ID") or ""),
                    desired_state=str(task.get("DesiredState") or ""),
                    state=str(status.get("State") or ""),
                    node_id=str(node_id) if node_id else None,
                    node_name=node_name,
                    error=str(status.get("Err") or ""),
                    message=str(status.get("Message") or ""),
                    image=task_image,
                    container_id=container_id,
                    status_timestamp=str(status.get("Timestamp") or "") or None,
                    health_status=health_status,
                    exit_code=exit_code,
                    memory_limit_bytes=memory_limit_bytes,
                    nano_cpus=nano_cpus,
                )
            )
        return tuple(rows)

    def inspect_service(self, name: str) -> SwarmServiceState | None:
        try:
            service = self.client.services.get(_validate_service_name(name))
        except docker.errors.NotFound:
            return None
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to inspect Swarm service {name!r}.",
                stage="swarm_inspection",
                code="SWARM_INSPECTION_UNKNOWN",
                recoverable=True,
                details={
                    "service": name,
                    "inspection": "UNKNOWN",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            ) from exc
        attrs = service.attrs or {}
        spec = attrs.get("Spec") or {}
        task_template = spec.get("TaskTemplate") or {}
        container_spec = task_template.get("ContainerSpec") or {}
        update_status = attrs.get("UpdateStatus") or {}
        mode = spec.get("Mode") or {}
        replicas = int((mode.get("Replicated") or {}).get("Replicas") or 0)
        restart_policy = task_template.get("RestartPolicy") or {}
        restart_condition = str(restart_policy.get("Condition") or "").strip().lower() or None
        restart_max_attempts = int(restart_policy.get("MaxAttempts") or 0)
        healthcheck = container_spec.get("Healthcheck") or {}
        healthcheck_test = healthcheck.get("Test") if isinstance(healthcheck, dict) else None
        healthcheck_configured = bool(
            healthcheck_test
            and [str(item).strip().upper() for item in healthcheck_test] != ["NONE"]
        )
        tasks = self._task_states(service, inspect_missing_health=healthcheck_configured)
        running = sum(
            1 for task in tasks
            if task.state.lower() == "running"
            and task.desired_state.lower() == "running"
        )
        return SwarmServiceState(
            name=str(service.name),
            service_id=str(service.id),
            replicas_desired=replicas,
            replicas_running=running,
            tasks=tasks,
            labels={
                str(key): str(value)
                for key, value in dict(spec.get("Labels") or {}).items()
            },
            service_image=str(container_spec.get("Image") or "").strip() or None,
            update_state=str(update_status.get("State") or "").strip().lower() or None,
            update_message=str(update_status.get("Message") or "").strip() or None,
            restart_condition=restart_condition,
            restart_max_attempts=restart_max_attempts,
            healthcheck_configured=healthcheck_configured,
        )
