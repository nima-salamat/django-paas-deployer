"""Fail-fast cleanup for required Ready App deployment failures."""

from __future__ import annotations

import logging
import uuid

from django.db import transaction

from deploy.models import DeploymentStatusChoices
from deployments.core.state.manager import StateManager
from services.lifecycle import bump_lifecycle

from .models import ApplicationInstance, ApplicationInstanceService, ApplicationStatus

logger = logging.getLogger(__name__)


def _queue_failure_cleanup(instance_id: str, generation: int) -> None:
    """Publish the durable failure-cleanup operation; reconciliation is fallback."""
    try:
        from .tasks import stop_failed_application_runtime

        stop_failed_application_runtime.apply_async(
            args=[str(instance_id), int(generation)],
            queue="deployments",
        )
    except Exception:
        logger.exception(
            "Could not queue Ready App failure cleanup for %s; durable reconciliation will retry.",
            instance_id,
        )


def request_application_failure_cleanup(
    instance_id: str,
    *,
    message: str,
    code: str = "APPLICATION_SERVICE_DEPLOYMENT_FAILED",
) -> int | None:
    """Fence child deployments and stop every child in reverse dependency order.

    The parent remains STOPPING until all child runtimes are confirmed stopped.
    Its original failure is preserved. A child-stop failure keeps the durable
    failure-cleanup operation retryable; an invalid dependency graph is
    surfaced as DEGRADED rather than falsely reporting a complete cleanup.
    """
    with transaction.atomic():
        instance = (
            ApplicationInstance.objects.select_for_update()
            .filter(pk=instance_id)
            .first()
        )
        if instance is None or instance.stage == "deletion_pending":
            return None

        already_cleaning = (
            instance.status == ApplicationStatus.STOPPING
            and instance.runtime_operation == "failure"
        )
        if already_cleaning:
            generation = int(instance.runtime_operation_generation or 0)
        else:
            legacy_failed_install = (
                instance.status == ApplicationStatus.FAILED
                and instance.stage == "service_failed"
            )
            if instance.status == ApplicationStatus.DEPLOYING and instance.cancel_requested:
                # An explicit user cancellation owns this lifecycle.
                return None
            if not (
                instance.status == ApplicationStatus.DEPLOYING
                or legacy_failed_install
            ):
                return None

            runtime_start = instance.runtime_operation == "start"
            if not legacy_failed_install or not instance.error_code:
                instance.error_code = str(code or "APPLICATION_SERVICE_DEPLOYMENT_FAILED")[:96]
            if message:
                instance.error_message = str(message)

            instance.status = ApplicationStatus.STOPPING
            instance.stage = "failure_cleanup_start" if runtime_start else "failure_cleanup"
            instance.runtime_operation = "failure"
            instance.runtime_operation_generation = int(
                instance.runtime_operation_generation or 0
            ) + 1
            generation = int(instance.runtime_operation_generation)
            instance.cancel_requested = False
            instance.save(update_fields=[
                "status", "stage", "runtime_operation",
                "runtime_operation_generation", "error_code",
                "error_message", "cancel_requested", "updated_at",
            ])

        # Lock Deploy + Service together, in the same join-lock shape used by
        # deployment workers. Separate Deploy-then-Service locks can deadlock
        # with workers that claim the pair in one SELECT FOR UPDATE statement.
        bindings = list(
            ApplicationInstanceService.objects
            .select_related("deploy", "service")
            .select_for_update(of=("deploy", "service"))
            .filter(instance_id=instance.pk)
        )
        for binding in bindings:
            deploy = binding.deploy
            if deploy is not None:
                failure_summary = str(instance.error_message or "A required Ready App service failed.").strip()
                reason = (
                    "Deployment cancelled because the owning Ready App failed: "
                    f"{failure_summary}"
                )[:500]
                if deploy.status == DeploymentStatusChoices.PENDING:
                    StateManager.transition_deploy_system_terminal(
                        deploy.pk,
                        DeploymentStatusChoices.CANCELLED,
                        update_fields={
                            "cancel_requested": True,
                            "stage": "cancelled",
                            "progress": 100,
                            "status_message": reason,
                            "error_message": "",
                        },
                        event_payload={
                            "event_id": str(uuid.uuid4()),
                            "trace_id": str(deploy.pk),
                            "deployment_id": str(deploy.pk),
                            "service_id": str(deploy.service_id),
                            "task_id": "ready-app-failure-cleanup",
                            "event_type": "deployment.cancelled.warning",
                            "stage": "cancelled",
                            "level": "warning",
                            "message": reason,
                            "progress": 100,
                            "details": {
                                "controlled_by": "ready_app_failure_cleanup",
                                "application_id": str(instance.pk),
                            },
                        },
                    )
                elif deploy.status in {
                    DeploymentStatusChoices.RUNNING,
                    DeploymentStatusChoices.ROLLING_BACK,
                }:
                    deploy.cancel_requested = True
                    deploy.status_message = reason[:500]
                    deploy.error_message = ""
                    deploy.save(update_fields=[
                        "cancel_requested", "status_message",
                        "error_message", "updated_at",
                    ])

            service = binding.service
            if service is None or already_cleaning:
                continue

            # Bump even when desired_state was already stopped: a previous
            # stop task may still carry the old generation. The new failure
            # cleanup owns a fresh fence for every child.
            lifecycle_generation = bump_lifecycle(
                service.pk,
                desired_state="stopped",
            )
            service.desired_state = "stopped"
            service.lifecycle_generation = lifecycle_generation
            update_fields = ["desired_state", "lifecycle_generation", "updated_at"]
            if str(service.status or "").lower() == "stopping":
                # Any earlier Stop All task now holds a stale generation.
                # Clear its lease so our failure coordinator can publish a
                # new stop task immediately instead of waiting for the lease.
                service.task_id = ""
                service.deploy_started = None
                update_fields.extend(["task_id", "deploy_started"])
            service.save(update_fields=update_fields)

        if not already_cleaning:
            transaction.on_commit(
                lambda iid=str(instance.pk), gen=int(generation):
                    _queue_failure_cleanup(iid, gen)
            )

    return generation
