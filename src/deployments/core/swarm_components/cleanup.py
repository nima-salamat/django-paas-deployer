"""Ownership-checked cleanup for Swarm services and task containers."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Iterable, Mapping

import docker
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from deployments.common.exceptions import DeploymentError
from deployments.core.swarm_compiler import _validate_service_name

logger = logging.getLogger(__name__)



class SwarmCleanup:
    """Remove only resources positively owned by the requested Service."""


    def __init__(
        self,
        client,
        service_names_for_service: Callable[[str], list[str]],
        *,
        remove_service: Callable[..., None] | None = None,
    ):
        self.client = client
        self.service_names_for_service = service_names_for_service
        self.remove_service = remove_service


    def cleanup_stale_process_services(
        self,
        *,
        service_id: str,
        desired_service_names: Iterable[str],
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Best-effort removal of process services no longer in the active graph."""
        service_id = str(service_id or "").strip()
        if not service_id:
            return [], []

        desired = {str(name) for name in desired_service_names}
        existing = set(self.service_names_for_service(service_id))
        stale = sorted(existing - desired)
        removed: list[str] = []
        failures: list[dict[str, str]] = []

        for name in stale:
            try:
                self.remove(name)
                removed.append(name)
            except Exception as exc:
                failures.append({"service": name, "error": str(exc)})

        if removed:
            logger.info(
                "Removed stale active-graph Swarm process services for service=%s: %s",
                service_id,
                removed,
            )
        if failures:
            logger.warning(
                "Some stale Swarm process services could not be removed for service=%s: %s",
                service_id,
                failures,
            )
        return removed, failures

    def cleanup_legacy_containers(self, *, service_id: str) -> int:
        """Remove old container-based runtime resources after Swarm activation."""
        removed = 0
        try:
            containers = self.client.containers.list(
                all=True,
                filters={"label": f"service.id={service_id}"},
            )
        except docker.errors.DockerException:
            return 0
        for container in containers:
            labels = getattr(container, "labels", {}) or {}
            if labels.get("managed-by") not in {"django-paas-deployer", "passdeployer"}:
                continue
            try:
                container.remove(force=True)
                removed += 1
            except docker.errors.DockerException:
                pass
        return removed

    @staticmethod

    def _managed_service_labels(service) -> dict[str, str]:
        """Return service ownership labels, including legacy task-template labels.

        Older Swarm resources may carry PassDeployer labels only on the
        ContainerSpec. Merge those labels only when the service-level value is
        absent; a conflicting non-empty service label always wins and causes
        the normal exact-owner check to fail closed.
        """
        attrs = service.attrs or {}
        spec = attrs.get("Spec") or {}
        task_template = spec.get("TaskTemplate") or {}
        container_spec = task_template.get("ContainerSpec") or {}
        labels = {
            str(key): str(value)
            for key, value in dict(spec.get("Labels") or {}).items()
        }
        container_labels = {
            str(key): str(value)
            for key, value in dict(container_spec.get("Labels") or {}).items()
        }
        for key, value in container_labels.items():
            if value.strip() and not str(labels.get(key) or "").strip():
                labels[key] = value
        return labels

    @staticmethod

    def is_owned_service_labels(labels: Mapping[str, Any] | None, service_id: str) -> bool:
        """Verify current and known legacy PassDeployer service ownership labels."""
        values = {str(key): str(value) for key, value in dict(labels or {}).items()}
        expected = str(service_id or "").strip()
        managed_by = str(values.get("managed-by") or "").strip().lower()
        owner = next(
            (
                str(values.get(key) or "").strip()
                for key in (
                    "passdeployer.service",
                    "service.id",
                    "io.passdeployer.service",
                )
                if str(values.get(key) or "").strip()
            ),
            "",
        )
        return bool(
            expected
            and managed_by in {"django-paas-deployer", "passdeployer"}
            and owner == expected
        )

    def _assert_service_owned(
        self,
        service,
        *,
        service_id: str | None = None,
    ) -> None:
        expected = str(service_id or "").strip()
        if not expected:
            return
        labels = self._managed_service_labels(service)
        if not self.is_owned_service_labels(labels, expected):
            runtime_owner = next(
                (
                    labels.get(key)
                    for key in (
                        "passdeployer.service",
                        "service.id",
                        "io.passdeployer.service",
                    )
                    if labels.get(key)
                ),
                None,
            )
            raise DeploymentError(
                f"Refusing to mutate unowned Swarm service {getattr(service, 'name', '')!r}.",
                stage="swarm_ownership",
                code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
                user_message="The existing runtime resource cannot be proven to belong to this service.",
                details={
                    "service": str(getattr(service, "name", "") or ""),
                    "service_id": expected,
                    "managed_by": labels.get("managed-by"),
                    "runtime_service_id": runtime_owner,
                },
            )

    def cleanup_stopped_task_containers(
        self,
        service_id: str,
        *,
        min_age_seconds: float = 300.0,
    ) -> dict[str, int]:
        """Remove old exited containers only for terminal tasks of an owned service.

        Swarm retains task history after a service update. A short grace period
        preserves recent failure diagnostics, and the desired-state check
        prevents deleting containers for tasks Swarm is still trying to run.
        """
        summary = {"seen": 0, "removed": 0, "skipped": 0, "failed": 0}
        terminal_task_states = {
            "complete", "failed", "shutdown", "rejected", "orphaned", "remove",
        }
        terminal_desired_states = {"shutdown", "remove"}
        terminal_container_states = {"exited", "dead"}
        age_limit = max(0.0, float(min_age_seconds))

        try:
            names = self.service_names_for_service(str(service_id))
        except Exception:
            logger.warning(
                "Could not enumerate Swarm services for stopped-task cleanup service=%s.",
                service_id,
                exc_info=True,
            )
            summary["failed"] += 1
            return summary

        for name in names:
            try:
                service = self.client.services.get(_validate_service_name(name))
                service.reload()
                self._assert_service_owned(service, service_id=str(service_id))
                tasks = service.tasks() or ()
            except docker.errors.NotFound:
                continue
            except Exception:
                logger.warning(
                    "Could not inspect Swarm tasks for cleanup service=%s name=%s.",
                    service_id,
                    name,
                    exc_info=True,
                )
                summary["failed"] += 1
                continue

            for task in tasks:
                summary["seen"] += 1
                status = task.get("Status") or {}
                task_state = str(status.get("State") or "").strip().lower()
                desired_state = str(
                    task.get("DesiredState") or status.get("DesiredState") or ""
                ).strip().lower()
                if (
                    task_state not in terminal_task_states
                    or desired_state not in terminal_desired_states
                ):
                    summary["skipped"] += 1
                    continue

                updated_text = str(
                    task.get("UpdatedAt") or status.get("Timestamp") or ""
                ).strip()
                updated_at = parse_datetime(updated_text) if updated_text else None
                if updated_at is None:
                    summary["skipped"] += 1
                    continue
                if timezone.is_naive(updated_at):
                    updated_at = timezone.make_aware(
                        updated_at,
                        timezone.get_current_timezone(),
                    )
                age_seconds = (timezone.now() - updated_at).total_seconds()
                if age_seconds < age_limit:
                    summary["skipped"] += 1
                    continue

                container_id = str(
                    (status.get("ContainerStatus") or {}).get("ContainerID") or ""
                ).strip()
                if not container_id:
                    summary["skipped"] += 1
                    continue

                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                    container_state = str(
                        getattr(container, "status", "") or ""
                    ).lower()
                    if container_state not in terminal_container_states:
                        summary["skipped"] += 1
                        continue
                    container.remove(force=True)
                    summary["removed"] += 1
                except docker.errors.NotFound:
                    summary["skipped"] += 1
                except docker.errors.DockerException:
                    summary["failed"] += 1
                    logger.warning(
                        "Could not remove stopped task container %s for service=%s.",
                        container_id,
                        service_id,
                        exc_info=True,
                    )

        if summary["removed"]:
            logger.info(
                "Removed %s stale stopped Swarm task container(s) for service=%s.",
                summary["removed"],
                service_id,
            )
        return summary

    def remove_service_group(self, service_id: str, *, timeout: float = 60.0) -> None:
        """Force-remove one owned Swarm process group and its local task containers.

        Swarm service removal is asynchronous and its task inventory can omit
        containers during restart/failure races. Capture task IDs first, then
        also discover local containers using exact PassDeployer ownership labels.
        Do not report convergence until the Swarm services and all locally
        visible, service-owned containers are gone.
        """
        expected_service_id = str(service_id or "").strip()
        if not expected_service_id:
            return

        names = self.service_names_for_service(expected_service_id)
        task_container_ids: set[str] = set()

        # Capture task IDs before deleting the service; after removal, Swarm may
        # immediately stop exposing the task history through Service.tasks().
        for name in names:
            try:
                service = self.client.services.get(_validate_service_name(name))
                service.reload()
                self._assert_service_owned(service, service_id=expected_service_id)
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
                    f"Unable to inspect Swarm tasks for service {name!r} before deletion.",
                    stage="swarm_cleanup",
                    code="SWARM_TASK_INSPECTION_UNKNOWN",
                    recoverable=True,
                    details={
                        "service": name,
                        "service_id": expected_service_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                ) from exc

        def _local_owned_task_container_ids() -> set[str]:
            """Find node-local task containers even if Swarm omitted task IDs."""
            try:
                api_client = getattr(self.client, "api", None)
                raw_list = getattr(api_client, "containers", None)
                if callable(raw_list):
                    # APIClient.containers returns summary records (Id/Labels)
                    # without the per-container inspect requests made by the
                    # high-level Collection.list() helper. A task may disappear
                    # between a list and inspect during normal Swarm teardown.
                    records = raw_list(all=True)
                    raw_records = True
                else:
                    # Compatibility for lightweight test clients and older
                    # adapters that expose only the high-level collection.
                    records = self.client.containers.list(all=True)
                    raw_records = False
            except Exception as exc:
                raise DeploymentError(
                    "Unable to enumerate local Docker containers during Swarm cleanup.",
                    stage="swarm_cleanup",
                    code="SWARM_CONTAINER_INVENTORY_UNKNOWN",
                    recoverable=True,
                    details={
                        "service_id": expected_service_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                ) from exc

            found: set[str] = set()
            for record in records or ():
                if raw_records:
                    attrs = record if isinstance(record, dict) else {}
                    labels = dict(attrs.get("Labels") or {})
                    container_id = str(attrs.get("Id") or attrs.get("ID") or "").strip()
                else:
                    attrs = getattr(record, "attrs", None) or {}
                    config = attrs.get("Config") or {}
                    labels = dict(config.get("Labels") or attrs.get("Labels") or {})
                    if not labels:
                        try:
                            labels = dict(getattr(record, "labels", None) or {})
                        except Exception:
                            labels = {}
                    container_id = str(
                        getattr(record, "id", "")
                        or attrs.get("Id")
                        or attrs.get("ID")
                        or ""
                    ).strip()
                if not self.is_owned_service_labels(labels, expected_service_id):
                    continue
                if container_id:
                    found.add(container_id)
            return found

        # A fallback inventory is essential for older Swarm task records and
        # orphaned local containers. Ownership must match both managed-by and
        # the exact service UUID before any force removal is attempted.
        task_container_ids.update(_local_owned_task_container_ids())

        for name in names:
            if self.remove_service is not None:
                self.remove_service(name, service_id=expected_service_id)
            else:
                self.remove(name, service_id=expected_service_id)

        deadline = time.monotonic() + max(float(timeout), 1.0)
        active_statuses = {"created", "running", "restarting", "paused"}
        last_remaining_services: list[str] = []
        last_remaining_containers: list[str] = []
        container_remove_errors: dict[str, str] = {}

        while True:
            try:
                last_remaining_services = self.service_names_for_service(
                    expected_service_id
                )
            except Exception as exc:
                raise DeploymentError(
                    "Unable to verify Swarm service removal.",
                    stage="swarm_cleanup",
                    code="SWARM_SERVICE_REMOVAL_UNKNOWN",
                    recoverable=True,
                    details={
                        "service_id": expected_service_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                ) from exc

            task_container_ids.update(_local_owned_task_container_ids())
            pending_containers: list[str] = []

            for container_id in sorted(task_container_ids):
                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to inspect task container {container_id!r} during Swarm removal.",
                        stage="swarm_cleanup",
                        code="SWARM_TASK_CONTAINER_INSPECTION_UNKNOWN",
                        recoverable=True,
                        details={
                            "service_id": expected_service_id,
                            "container_id": container_id,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    ) from exc

                container_status = str(
                    getattr(container, "status", "") or ""
                ).strip().lower()

                # Wait until Swarm has removed its Service objects before
                # force-removing task containers; otherwise a live scheduler
                # could recreate a task while its service still exists.
                if last_remaining_services and container_status in active_statuses:
                    pending_containers.append(container_id)
                    continue

                try:
                    container.remove(force=True)
                    container_remove_errors.pop(container_id, None)
                except docker.errors.NotFound:
                    container_remove_errors.pop(container_id, None)
                    continue
                except docker.errors.DockerException as exc:
                    # Swarm can briefly retain an internal task reference after
                    # the service disappears. Retry until the cleanup deadline.
                    container_remove_errors[container_id] = str(exc)[:1000]
                    pending_containers.append(container_id)
                    continue

                # Verify the Docker daemon actually removed the container. A
                # successful API response alone is not treated as convergence.
                try:
                    remaining = self.client.containers.get(container_id)
                    remaining.reload()
                    pending_containers.append(container_id)
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to verify removal of task container {container_id!r}.",
                        stage="swarm_cleanup",
                        code="SWARM_TASK_CONTAINER_REMOVE_VERIFY_FAILED",
                        recoverable=True,
                        details={
                            "service_id": expected_service_id,
                            "container_id": container_id,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    ) from exc

            # Rescan after removals so containers created during the initial
            # teardown race cannot be mistaken for a fully-clean runtime.
            local_remaining = _local_owned_task_container_ids()
            last_remaining_containers = sorted(
                set(pending_containers) | local_remaining
            )

            if not last_remaining_services and not last_remaining_containers:
                logger.info(
                    "Removed Swarm runtime for service %s; task containers are absent.",
                    expected_service_id,
                )
                return

            if time.monotonic() >= deadline:
                raise DeploymentError(
                    f"Swarm runtime for service {expected_service_id!r} did not fully converge before the cleanup deadline.",
                    stage="swarm_cleanup",
                    code="SWARM_GROUP_REMOVE_TIMEOUT",
                    recoverable=True,
                    details={
                        "service_id": expected_service_id,
                        "remaining_services": list(last_remaining_services),
                        "remaining_container_ids": list(last_remaining_containers),
                        "container_remove_errors": dict(container_remove_errors),
                        "timeout_seconds": float(timeout),
                    },
                )

            time.sleep(0.25)

    def remove(
        self,
        name: str,
        *,
        service_id: str | None = None,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if cancel_check is not None and cancel_check():
            raise DeploymentError(
                "Swarm removal was cancelled before runtime mutation.",
                stage="swarm_remove",
                code="SWARM_OPERATION_CANCELLED",
            )
        try:
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=service_id)
            service.remove()
        except docker.errors.NotFound:
            return
