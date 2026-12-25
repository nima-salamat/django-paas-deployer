"""Owned Swarm service lifecycle operations."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Mapping

import docker

from deployments.common.exceptions import DeploymentError
from deployments.core.swarm_compiler import _validate_replicas, _validate_service_name
from deployments.core.swarm_components.task_inspector import SwarmServiceState

logger = logging.getLogger(__name__)



class SwarmLifecycle:
    """Coordinate scale, rollback, stop, drain, and group observation."""


    def __init__(
        self,
        client,
        *,
        assert_active: Callable,
        assert_service_owned: Callable,
        inspect_service: Callable,
        wait_ready: Callable,
        service_names_for_service: Callable,
    ):
        self.client = client
        self.assert_active = assert_active
        self._assert_service_owned = assert_service_owned
        self.inspect_service = inspect_service
        self.wait_ready = wait_ready
        self.service_names_for_service = service_names_for_service


    def scale_service(
        self,
        name: str,
        replicas: int,
        *,
        timeout: float = 180.0,
        service_id: str | None = None,
    ) -> SwarmServiceState:
        """Scale an existing Swarm service without rebuilding its image."""
        self.assert_active()
        replicas = _validate_replicas(replicas)
        service = self.client.services.get(_validate_service_name(name))
        service.reload()
        self._assert_service_owned(service, service_id=service_id)
        from docker.types import ServiceMode
        operation = {
            "name": str(service.name),
            "preexisting": True,
            "mutation_started": True,
            "mutation_succeeded": False,
            "operation": "scale",
            "replicas": replicas,
        }
        try:
            service.update(mode=ServiceMode(mode="replicated", replicas=replicas))
            operation["mutation_succeeded"] = True
        except docker.errors.APIError as exc:
            raise DeploymentError(
                f"Unable to scale Swarm service {name!r}: {exc}",
                stage="swarm_scale",
                code="SWARM_SCALE_FAILED",
                recoverable=True,
                details={"service": name, "replicas": replicas},
            ) from exc
        finally:
            self._last_apply_operation = operation

        observed = self.inspect_service(name)
        if observed is None:
            raise DeploymentError(
                f"Swarm service {name!r} disappeared after scaling.",
                stage="swarm_scale",
                code="SWARM_SERVICE_MISSING",
            )
        if replicas == 0:
            return observed
        expected_image = observed.service_image
        return self.wait_ready(
            name,
            timeout=max(30.0, float(timeout)),
            expected_image=expected_image,
        )

    def rollback_service(self, name: str, *, service_id: str | None = None) -> bool:
        """Request a server-side rollback to the previous Swarm service spec."""
        service = self.client.services.get(_validate_service_name(name))
        service.reload()
        self._assert_service_owned(service, service_id=service_id)
        attrs = service.attrs or {}
        update_state = str((attrs.get("UpdateStatus") or {}).get("State") or "").strip().lower()
        if update_state in {"rollback_started", "rollback_paused", "rollback_completed"}:
            return False

        version = int(
            ((attrs.get("Version") or {}).get("Index"))
            or getattr(service, "version", 0)
            or 0
        )
        if version <= 0:
            raise DeploymentError(
                f"Cannot rollback Swarm service {name!r}: missing service version.",
                stage="rollback",
                code="SWARM_ROLLBACK_VERSION_MISSING",
            )

        api = self.client.api
        url = api._url("/services/{0}/update", service.id)
        response = api._post_json(
            url,
            data={},
            params={"version": version, "rollback": "previous"},
        )
        api._result(response, json=True)
        return True

    def stop(
        self,
        name: str,
        *,
        service_id: str | None = None,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if cancel_check is not None and cancel_check():
            raise DeploymentError(
                "Swarm stop was cancelled before runtime mutation.",
                stage="swarm_stop",
                code="SWARM_OPERATION_CANCELLED",
            )
        try:
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=service_id)
            # Use the same versioned Swarm update path as other replica changes.
            self.scale_service(name, 0, timeout=0.0, service_id=service_id)
        except docker.errors.NotFound:
            return

    def wait_service_group_stopped(self, service_id: str, *, timeout: float = 30.0) -> bool:
        """Wait until every managed Swarm process has zero running tasks."""
        deadline = time.monotonic() + max(float(timeout), 0.0)
        while True:
            names = self.service_names_for_service(service_id)
            if not names:
                return True
            pending = False
            for name in names:
                try:
                    state = self.inspect_service(name)
                except Exception:
                    pending = True
                    continue
                if state is not None and (
                    state.replicas_desired > 0 or state.replicas_running > 0
                ):
                    pending = True
                    break
            if not pending:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def drain_service_group(self, service_id: str, *, timeout: float = 60.0) -> bool:
        """Stop the owned process group and release stopped task containers."""
        names = self.service_names_for_service(service_id)
        task_container_ids: set[str] = set()
        for name in names:
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=str(service_id))
            for task in service.tasks() or ():
                status = task.get("Status") or {}
                container_id = str((status.get("ContainerStatus") or {}).get("ContainerID") or "").strip()
                if container_id:
                    task_container_ids.add(container_id)

        self.stop_service_group(str(service_id))
        deadline = time.monotonic() + max(float(timeout), 1.0)
        active_statuses = {"created", "running", "restarting", "paused"}
        while True:
            pending = False
            for container_id in sorted(task_container_ids):
                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to inspect task container {container_id!r} while draining.",
                        stage="swarm_drain",
                        code="SWARM_TASK_CONTAINER_INSPECTION_UNKNOWN",
                        recoverable=True,
                        details={"service_id": str(service_id), "container_id": container_id, "error": str(exc)},
                    ) from exc
                if str(getattr(container, "status", "") or "").lower() in active_statuses:
                    pending = True
                    break

            for name in names:
                try:
                    service = self.client.services.get(_validate_service_name(name))
                    service.reload()
                    self._assert_service_owned(service, service_id=str(service_id))
                    for task in service.tasks() or ():
                        status = task.get("Status") or {}
                        container_id = str(
                            (status.get("ContainerStatus") or {}).get("ContainerID") or ""
                        ).strip()
                        if container_id:
                            task_container_ids.add(container_id)
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to refresh Swarm task inventory for {name!r} while draining.",
                        stage="swarm_drain",
                        code="SWARM_TASK_INSPECTION_UNKNOWN",
                        recoverable=True,
                        details={"service_id": str(service_id), "service": name, "error": str(exc)},
                    ) from exc
                state = self.inspect_service(name)
                if state is not None and (state.replicas_desired > 0 or state.replicas_running > 0):
                    pending = True
                    break

            if not pending:
                for container_id in sorted(task_container_ids):
                    try:
                        container = self.client.containers.get(container_id)
                        container.reload()
                        if str(getattr(container, "status", "") or "").lower() not in active_statuses:
                            container.remove(force=True)
                    except docker.errors.NotFound:
                        continue
                    except docker.errors.DockerException as exc:
                        raise DeploymentError(
                            f"Unable to remove drained task container {container_id!r}.",
                            stage="swarm_drain",
                            code="SWARM_TASK_CONTAINER_REMOVE_FAILED",
                            recoverable=True,
                            details={"service_id": str(service_id), "container_id": container_id, "error": str(exc)},
                        ) from exc
                return True

            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def restart_service_group(self, service_id: str, *, timeout: float = 60.0) -> dict[str, SwarmServiceState]:
        """Restart every managed process service for one application in order."""
        names = self.service_names_for_service(service_id)
        if not names:
            raise DeploymentError(
                f"No managed Swarm process services were found for service {service_id!r}.",
                stage="swarm_restart",
                code="SWARM_SERVICE_GROUP_NOT_FOUND",
                user_message="The service has no managed Swarm runtime to restart.",
                details={"service_id": str(service_id)},
            )
        states: dict[str, SwarmServiceState] = {}
        for name in names:
            current = self.inspect_service(name)
            target_replicas = max(1, int(current.replicas_desired or 1)) if current is not None else 1
            self.stop(name, service_id=str(service_id))
            deadline = time.monotonic() + float(timeout)
            while time.monotonic() < deadline:
                state = self.inspect_service(name)
                if state is None or state.replicas_running == 0:
                    break
                time.sleep(0.5)
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=str(service_id))
            states[name] = self.scale_service(
                name, target_replicas, timeout=timeout, service_id=str(service_id)
            )
        return states

    def stop_service_group(self, service_id: str) -> None:
        """Scale every managed process to zero, attempting all even on errors."""
        failures: list[dict[str, str]] = []
        for name in self.service_names_for_service(service_id):
            try:
                self.stop(name, service_id=str(service_id))
            except Exception as exc:
                failures.append({
                    "service": str(name),
                    "error": str(exc) or type(exc).__name__,
                    "error_type": type(exc).__name__,
                })
        if failures:
            raise DeploymentError(
                f"Unable to stop every Swarm process for service {service_id!r}.",
                stage="swarm_stop",
                code="SWARM_GROUP_STOP_FAILED",
                recoverable=True,
                details={
                    "service_id": str(service_id),
                    "failed_services": failures,
                },
            )

    def inspect_group(self, service_id: str, *, names: list[str] | None = None) -> dict[str, SwarmServiceState]:
        result: dict[str, SwarmServiceState] = {}
        names = names or self.service_names_for_service(service_id)
        for name in names:
            state = self.inspect_service(name)
            if state is not None:
                result[name] = state
        return result
