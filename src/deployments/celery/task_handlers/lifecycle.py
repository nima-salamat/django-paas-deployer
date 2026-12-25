"""Lifecycle Celery task handlers for restart and immutable-release rollback.

The task registrations, names, argument signatures and retry policies stay
in tasks.py. Handlers receive the original Celery Task instance so request
identity, retries and self.retry() behavior are preserved.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from core.global_settings.config import SERVICE_STATUS_CHOICES
from deploy.models import Deploy, DeploymentStatusChoices
from deployments.common.exceptions import (
    DeploymentError,
    InvalidServiceStateError,
)
from deployments.core.state.manager import StateManager
from services.models import Service
from services.revisioning import get_active_deploy

logger = logging.getLogger("deployments.celery.tasks")


def handle_restart_service(task, service_id, expected_lifecycle_generation=None) -> None:
    """Restart the current runtime without rebuilding or mutating its Deploy."""
    from deployments.core.state.locks import acquire_service_deployment_lock
    from deployments.core.manager.container_manager import Container
    from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver

    task_id = str(task.request.id or "")
    try:
        with acquire_service_deployment_lock(service_id):
            service = Service.objects.filter(pk=service_id).first()
            if service is None:
                logger.info("Skipping restart for deleted service=%s.", service_id)
                return

            generation = int(service.lifecycle_generation or 0)
            if (
                expected_lifecycle_generation is not None
                and generation != int(expected_lifecycle_generation)
            ):
                logger.info(
                    "Skipping stale restart for service=%s expected_generation=%s actual_generation=%s.",
                    service_id,
                    expected_lifecycle_generation,
                    generation,
                )
                return
            if (
                service.status != SERVICE_STATUS_CHOICES.QUEUED
                or str(service.task_id or "") != task_id
                or str(service.desired_state or "").lower() != "running"
            ):
                logger.info(
                    "Skipping restart without current lifecycle ownership for service=%s status=%s task=%s owner=%s desired=%s.",
                    service_id,
                    service.status,
                    task_id,
                    service.task_id,
                    service.desired_state,
                )
                return

            resolver = DjangoRuntimeSelectionResolver()
            selection = resolver.resolve(
                service=service,
                revision=getattr(service, "active_revision", None),
                deployment=get_active_deploy(service),
                probe=True,
            )
            runtime = resolver.registry.resolve_adapter(selection)
            result = runtime.restart_service_group(str(service.pk))
            if not getattr(result, "success", False):
                raise DeploymentError(
                    "The Swarm runtime did not confirm the service-group restart.",
                    stage="restart",
                    code="SWARM_RESTART_NOT_CONFIRMED",
                    recoverable=True,
                )

            backend = getattr(runtime, "runtime", None)
            if backend is not None and hasattr(backend, "service_names_for_service"):
                names = backend.service_names_for_service(str(service.pk))
                observations = [backend.inspect_service(name) for name in names]
                incomplete = [
                    {
                        "name": name,
                        "replicas_desired": int(state.replicas_desired or 0) if state else 0,
                        "replicas_running": int(state.replicas_running or 0) if state else 0,
                    }
                    for name, state in zip(names, observations)
                    if (
                        state is None
                        or int(state.replicas_desired or 0) <= 0
                        or int(state.replicas_running or 0) != int(state.replicas_desired or 0)
                    )
                ]
                if incomplete:
                    raise DeploymentError(
                        "Not every Swarm process replica returned to the running state after restart.",
                        stage="restart_readiness",
                        code="SWARM_RESTART_READINESS_FAILED",
                        recoverable=True,
                        details={"incomplete_processes": incomplete},
                    )

            with transaction.atomic():
                locked = Service.objects.select_for_update().filter(pk=service_id).first()
                if locked is None:
                    return
                if (
                    int(locked.lifecycle_generation or 0) != generation
                    or str(locked.task_id or "") != task_id
                    or str(locked.desired_state or "").lower() != "running"
                ):
                    logger.info(
                        "Runtime restart completed for service=%s but state projection lost its lifecycle fence.",
                        service_id,
                    )
                    return
                StateManager.transition_service(
                    service_id,
                    SERVICE_STATUS_CHOICES.RUNNING,
                    update_fields={
                        "desired_state": "running",
                        "task_id": None,
                        "deploy_started": None,
                        "deployed_at": timezone.now(),
                    },
                )
            logger.info("Restarted runtime service group for service=%s backend=%s", service_id, selection.backend)
            return
    except InvalidServiceStateError:
        logger.info("Restart skipped for service=%s because its lifecycle state changed.", service_id)
        return
    except Exception as exc:
        if task.request.retries < task.max_retries:
            logger.warning(
                "Restart failed for service=%s attempt=%s/%s: %s",
                service_id,
                task.request.retries + 1,
                task.max_retries + 1,
                exc,
            )
            raise task.retry(exc=exc)

        logger.exception("Restart exhausted retries for service=%s", service_id)
        try:
            with transaction.atomic():
                locked = Service.objects.select_for_update().filter(pk=service_id).first()
                if (
                    locked is not None
                    and str(locked.task_id or "") == task_id
                    and (
                        expected_lifecycle_generation is None
                        or int(locked.lifecycle_generation or 0) == int(expected_lifecycle_generation)
                    )
                    and locked.status == SERVICE_STATUS_CHOICES.QUEUED
                ):
                    StateManager.transition_service(
                        service_id,
                        SERVICE_STATUS_CHOICES.FAILED,
                        update_fields={"task_id": None, "deploy_started": None},
                    )
        except Exception:
            logger.exception("Failed to persist final restart failure for service=%s.", service_id)
        raise


def handle_rollback_deployment(
    task,
    deployment_id: str | int,
    *,
    expected_lifecycle_generation: int,
    expected_previous_deploy_id: str,
) -> None:
    """Restore a previously promoted immutable Release through RuntimeContract."""
    from deployments.celery.services.rollback_service import ReleaseRollbackService

    task_id = str(task.request.id or "")
    try:
        ReleaseRollbackService().execute(
            deployment_id,
            task_id=task_id,
            expected_lifecycle_generation=int(expected_lifecycle_generation),
            expected_previous_deploy_id=str(expected_previous_deploy_id),
            allow_owned_retry=bool(task.request.retries),
        )
    except InvalidServiceStateError:
        logger.info(
            "Rollback attempt=%s lost its lifecycle precondition or owner; terminalizing only its own row.",
            deployment_id,
        )
        try:
            with transaction.atomic():
                locked = Deploy.objects.select_for_update().filter(pk=deployment_id).first()
                if (
                    locked is not None
                    and str(locked.execution_task_id or "") == task_id
                    and locked.status in (
                        DeploymentStatusChoices.PENDING,
                        DeploymentStatusChoices.RUNNING,
                    )
                ):
                    StateManager.transition_deploy_terminal_if_owned(
                        locked.pk,
                        DeploymentStatusChoices.CANCELLED,
                        task_id=task_id,
                        update_fields={
                            "stage": "cancelled",
                            "status_message": "Rollback was superseded by another lifecycle operation.",
                            "rollback_status": "failed",
                        },
                    )
        except Exception:
            logger.exception("Could not terminalize stale rollback attempt=%s.", deployment_id)
        return
    except Exception as exc:
        retry_owner = Deploy.objects.filter(
            pk=deployment_id,
            execution_task_id=task_id,
            service__task_id=task_id,
            status=DeploymentStatusChoices.RUNNING,
            cancel_requested=False,
        ).exists()
        if (
            bool(getattr(exc, "recoverable", False))
            and retry_owner
            and task.request.retries < task.max_retries
        ):
            logger.warning(
                "Recoverable rollback failure attempt=%s retry=%s/%s: %s",
                deployment_id,
                task.request.retries + 1,
                task.max_retries + 1,
                exc,
            )
            raise task.retry(exc=exc)

        logger.exception("Rollback attempt=%s failed.", deployment_id)
        try:
            with transaction.atomic():
                locked = (
                    Deploy.objects.select_for_update()
                    .filter(pk=deployment_id)
                    .first()
                )
                if (
                    locked is not None
                    and str(locked.execution_task_id or "") == task_id
                    and locked.status in (
                        DeploymentStatusChoices.PENDING,
                        DeploymentStatusChoices.RUNNING,
                    )
                ):
                    StateManager.transition_deploy_terminal_if_owned(
                        locked.pk,
                        DeploymentStatusChoices.FAILED,
                        task_id=task_id,
                        update_fields={
                            "stage": "rollback_failed",
                            "status_message": "Release rollback failed before it could be completed.",
                            "error_message": str(getattr(exc, "user_message", None) or "Rollback failed.")[:1000],
                            "rollback_status": "failed",
                            "reconciliation_required": True,
                        },
                    )
                    previous_deploy_id = locked.previous_deploy_id
                    service = Service.objects.select_for_update().filter(
                        pk=locked.service_id
                    ).first()
                    if (
                        service is not None
                        and str(service.task_id or "") == task_id
                        and service.status in (
                            SERVICE_STATUS_CHOICES.QUEUED,
                            SERVICE_STATUS_CHOICES.DEPLOYING,
                        )
                    ):
                        StateManager.transition_service(
                            service.pk,
                            SERVICE_STATUS_CHOICES.FAILED,
                            update_fields={"task_id": None, "deploy_started": None},
                        )
                    if previous_deploy_id:
                        Deploy.objects.filter(pk=previous_deploy_id).update(
                            rollback_status="failed",
                            updated_at=timezone.now(),
                        )
        except Exception:
            logger.exception("Could not terminalize failed rollback attempt=%s.", deployment_id)
        raise


__all__ = ["handle_restart_service", "handle_rollback_deployment"]
