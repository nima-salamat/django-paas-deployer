"""
deployments/core/state/manager.py
---------------------------------
Transactional state transitions with explicit validation.

This is the SINGLE entry point for mutating ``Service.status`` and
``Deploy.status``.  Every transition is:

  1. Validated against ``deployments.common.state_machine``.
  2. Performed inside ``transaction.atomic`` with ``select_for_update``.
  3. Logged with structured context (entity, src, dst, ids).

The legacy ``ServiceStateManager`` class (in celery/service_status.py)
is kept as a thin wrapper that delegates here, so existing call sites
keep working — but NEW code should call ``StateManager`` directly.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from django.db import transaction
from django.utils import timezone

from deployments.common import state_machine as sm
from deployments.common.exceptions import InvalidServiceStateError

logger = logging.getLogger(__name__)


class ActivationOutcome:
    ACTIVATED = "activated"
    CANCELLED = "cancelled"
    STALE_OWNER = "stale_owner"
    ACTIVATION_CONFLICT = "activation_conflict"


def _sync_ready_app_parent_status(service_id) -> None:
    try:
        from app_catalog.lifecycle import sync_application_status_for_service
        sync_application_status_for_service(service_id)
    except Exception:
        logger.exception(
            "Ready App parent status synchronization failed for child service=%s",
            service_id,
        )


def _invalidate_service_cache(user_id) -> None:
    try:
        from core.app_cache import invalidate_user_services
        invalidate_user_services(user_id)
    except Exception:
        logger.exception("Service cache invalidation failed for user=%s", user_id)


class StateManager:
    """
    Single source of truth for Service / Deploy state mutations.

    All methods are classmethods — the class is a namespace, not an
    instance.  Each method:
      * Opens a short ``transaction.atomic`` block.
      * Locks the relevant row(s) with ``select_for_update``.
      * Validates the transition via ``state_machine.check_*_transition``.
      * Performs the update.
      * Returns the updated entity (re-fetched, so caller sees fresh state).
    """

    # ------------------------------------------------------------------
    # Service transitions
    # ------------------------------------------------------------------

    @classmethod
    def transition_service(
        cls,
        service_id: int,
        target: str,
        *,
        update_fields: Optional[dict] = None,
        allow_runtime_reconciliation: bool = False,
        expected_lifecycle_generation: int | None = None,
        expected_active_revision_id: str | None = None,
        expected_desired_state: str | None = None,
    ) -> None:
        """
        Transition a Service to ``target`` with explicit validation.

        Runtime reconciliation may opt in to restoring an observed-live
        service from a stale FAILED/STOPPED projection. These recovery edges
        are intentionally not part of the general lifecycle transition table.
        """
        from services.models import Service  # type: ignore

        with transaction.atomic():
            service = (
                Service.objects
                .select_for_update()
                .filter(pk=service_id)
                .first()
            )
            if service is None:
                raise InvalidServiceStateError(
                    f"Service {service_id} does not exist.",
                    details={"service_id": service_id},
                )

            if (
                expected_lifecycle_generation is not None
                and int(getattr(service, "lifecycle_generation", 0) or 0)
                != int(expected_lifecycle_generation)
            ):
                raise InvalidServiceStateError(
                    "Service lifecycle generation changed before the state update.",
                    details={
                        "service_id": service_id,
                        "expected_lifecycle_generation": int(expected_lifecycle_generation),
                        "actual_lifecycle_generation": int(
                            getattr(service, "lifecycle_generation", 0) or 0
                        ),
                    },
                )
            if (
                expected_active_revision_id is not None
                and str(service.active_revision_id or "")
                != str(expected_active_revision_id or "")
            ):
                raise InvalidServiceStateError(
                    "Service active revision changed before the state update.",
                    details={
                        "service_id": service_id,
                        "expected_active_revision_id": str(expected_active_revision_id or ""),
                        "actual_active_revision_id": str(service.active_revision_id or ""),
                    },
                )
            if (
                expected_desired_state is not None
                and str(service.desired_state or "").lower()
                != str(expected_desired_state or "").lower()
            ):
                raise InvalidServiceStateError(
                    "Service desired state changed before the state update.",
                    details={
                        "service_id": service_id,
                        "expected_desired_state": str(expected_desired_state),
                        "actual_desired_state": str(service.desired_state or ""),
                    },
                )

            src = service.status
            runtime_reconciliation = (
                allow_runtime_reconciliation
                and target == sm.SERVICE_RUNNING
                and src in {sm.SERVICE_FAILED, sm.SERVICE_STOPPED}
            )
            try:
                if not runtime_reconciliation:
                    sm.check_service_transition(src, target)
            except sm.InvalidTransition as exc:
                raise InvalidServiceStateError(
                    str(exc),
                    details={
                        "entity": "Service",
                        "service_id": service_id,
                        "src": src,
                        "target": target,
                        "allowed": list(exc.allowed),
                    },
                ) from exc

            updates = {"status": target}
            if update_fields:
                updates.update(update_fields)

            # Standard bookkeeping for each target state.
            now = timezone.now()
            if target == sm.SERVICE_RUNNING:
                updates.setdefault("deployed_at", now)
                updates["deploy_started"] = None
                updates["task_id"] = None
            elif target in (sm.SERVICE_STOPPED, sm.SERVICE_FAILED):
                updates["deploy_started"] = None
                updates["task_id"] = None
            elif target == sm.SERVICE_DEPLOYING:
                updates.setdefault("deploy_started", now)

            Service.objects.filter(pk=service_id).update(**updates)
            # QuerySet.update() bypasses Django model signals, so explicitly
            # invalidate the user-facing service cache only after this state
            # transition commits successfully.
            user_id = service.user_id
            transaction.on_commit(
                lambda user_id=user_id: _invalidate_service_cache(user_id)
            )
            transaction.on_commit(
                lambda sid=service_id: _sync_ready_app_parent_status(sid)
            )
            logger.info(
                "StateManager: service %s %s -> %s",
                service_id, src, target,
                extra={"entity": "Service", "service_id": service_id,
                       "src": src, "dst": target},
            )

    @classmethod
    def _project_service_after_cancellation(
        cls,
        service,
        *,
        task_id: str | None = None,
        details: Optional[dict] = None,
    ) -> None:
        """Restore the Service projection after a deployment cancellation.

        A cancelled replacement keeps the previously active revision running.
        A cancelled first deployment returns to STOPPED once its runtime cleanup
        has completed. Failed rollback/cleanup is surfaced as FAILED and remains
        eligible for desired-state reconciliation.
        """
        from core.global_settings.config import SERVICE_STATUS_CHOICES

        if service is None or service.status not in (
            SERVICE_STATUS_CHOICES.QUEUED,
            SERVICE_STATUS_CHOICES.DEPLOYING,
        ):
            return
        if (
            task_id
            and str(service.task_id or "")
            and str(service.task_id or "") != str(task_id)
        ):
            return

        desired_state = str(getattr(service, "desired_state", "") or "").strip().lower()
        # Service deletion has its own orchestrator and generation fence. A
        # cancelled child deployment must never resurrect that service.
        if desired_state == "deleted":
            return

        info = dict(details or {})
        cleanup_failed = bool(
            info.get("cleanup_failed")
            or info.get("rollback_failed")
        )
        has_previous_revision = bool(
            getattr(service, "active_revision_id", None)
            or getattr(service, "selected_deploy_id", None)
        )
        if cleanup_failed:
            target = SERVICE_STATUS_CHOICES.FAILED
            projected_desired_state = desired_state or (
                "running" if has_previous_revision else "stopped"
            )
        elif desired_state == "stopped":
            target = SERVICE_STATUS_CHOICES.STOPPED
            projected_desired_state = "stopped"
        elif desired_state == "running" and has_previous_revision:
            target = SERVICE_STATUS_CHOICES.RUNNING
            projected_desired_state = "running"
        elif has_previous_revision:
            target = SERVICE_STATUS_CHOICES.RUNNING
            projected_desired_state = "running"
        else:
            target = SERVICE_STATUS_CHOICES.STOPPED
            projected_desired_state = "stopped"

        cls.transition_service(
            service.pk,
            target,
            update_fields={
                "desired_state": projected_desired_state,
                "task_id": None,
                "deploy_started": None,
            },
        )

    @classmethod
    def transition_deploy(
        cls,
        deploy_id: int,
        target: str,
        *,
        update_fields: Optional[dict] = None,
    ) -> None:
        """
        Transition a Deploy to ``target`` with explicit validation.
        """
        from deploy.models import Deploy  # type: ignore

        with transaction.atomic():
            deploy = (
                Deploy.objects
                .select_for_update()
                .filter(pk=deploy_id)
                .first()
            )
            if deploy is None:
                raise InvalidServiceStateError(
                    f"Deploy {deploy_id} does not exist.",
                    details={"deploy_id": deploy_id},
                )

            src = deploy.status
            try:
                sm.check_deploy_transition(src, target)
            except sm.InvalidTransition as exc:
                raise InvalidServiceStateError(
                    str(exc),
                    details={
                        "entity": "Deploy",
                        "deploy_id": deploy_id,
                        "src": src,
                        "target": target,
                        "allowed": list(exc.allowed),
                    },
                ) from exc

            updates = {"status": target}
            if update_fields:
                updates.update(update_fields)

            now = timezone.now()
            updates["updated_at"] = now
            if target == sm.DEPLOY_PENDING:
                # A queued execution has not started yet. Clear every timestamp
                # that can participate in the lifecycle deadline so a reused
                # Deploy row starts with a fresh execution budget.
                updates.setdefault("started_at", None)
                updates.setdefault("completed_at", None)
                updates.setdefault("worker_heartbeat_at", None)
                updates.setdefault("base_image_wait_started_at", None)
                updates.setdefault("base_image_ready_at", None)
                updates.setdefault("application_started_at", None)
            elif target == sm.DEPLOY_RUNNING:
                updates.setdefault("started_at", now)
            elif target in (
                sm.DEPLOY_SUCCEEDED, sm.DEPLOY_FAILED,
                sm.DEPLOY_CANCELLED, sm.DEPLOY_ROLLED_BACK,
            ):
                updates.setdefault("completed_at", now)
                updates["worker_heartbeat_at"] = now
                updates["execution_task_id"] = ""

            Deploy.objects.filter(pk=deploy_id).update(**updates)
            logger.info(
                "StateManager: deploy %s %s -> %s",
                deploy_id, src, target,
                extra={"entity": "Deploy", "deploy_id": deploy_id,
                       "src": src, "dst": target},
            )

    # ------------------------------------------------------------------
    # Convenience helpers (used by deploy_service / stop_service)
    # ------------------------------------------------------------------

    @classmethod
    def activate_revision_and_succeed(
        cls,
        deploy_id: int,
        revision_id,
        *,
        task_id: str | None = None,
        expected_lifecycle_generation: int | None = None,
        expected_previous_deploy_id: str | None = None,
        enforce_previous_deploy: bool = False,
        expected_active_revision_id: str | None = None,
        allow_active_revision_replacement: bool = False,
        outcome: dict[str, str] | None = None,
        update_fields: Optional[dict] = None,
        event_payload: Optional[dict] = None,
    ) -> bool:
        """Atomically prove ownership, activation fences, and commit success."""
        from deploy.models import Deploy, DeploymentEventOutbox  # type: ignore
        from services.models import Service  # type: ignore
        from services.revisioning import activate_revision_locked

        def rejected(reason: str) -> bool:
            if outcome is not None:
                outcome["value"] = reason
            return False

        with transaction.atomic():
            deploy = Deploy.objects.select_for_update().filter(pk=deploy_id).first()
            if deploy is None or sm.is_deploy_terminal(deploy.status):
                return rejected(ActivationOutcome.STALE_OWNER)
            if task_id and str(deploy.execution_task_id or "") != str(task_id):
                return rejected(ActivationOutcome.STALE_OWNER)
            if deploy.cancel_requested:
                return rejected(ActivationOutcome.CANCELLED)
            # Activation is only valid for the immutable revision this Deploy
            # actually executed. Without this check, a caller with a valid
            # running task could accidentally promote an unrelated revision.
            if not deploy.revision_id or str(deploy.revision_id) != str(revision_id):
                logger.warning(
                    "Refusing deploy activation with mismatched revision: "
                    "deploy=%s deploy_revision=%s requested_revision=%s",
                    deploy_id,
                    getattr(deploy, "revision_id", None),
                    revision_id,
                )
                return rejected(ActivationOutcome.ACTIVATION_CONFLICT)
            try:
                sm.check_deploy_transition(deploy.status, sm.DEPLOY_SUCCEEDED)
            except sm.InvalidTransition:
                return rejected(ActivationOutcome.STALE_OWNER)

            service = (
                Service.objects.select_for_update()
                .filter(pk=deploy.service_id)
                .first()
            )
            if service is None:
                return rejected(ActivationOutcome.STALE_OWNER)

            if expected_lifecycle_generation is not None:
                actual_generation = int(getattr(service, "lifecycle_generation", 0) or 0)
                if actual_generation != int(expected_lifecycle_generation):
                    logger.info(
                        "Refusing deploy activation after service lifecycle changed: "
                        "deploy=%s expected_generation=%s actual_generation=%s",
                        deploy_id,
                        expected_lifecycle_generation,
                        actual_generation,
                    )
                    return rejected(ActivationOutcome.STALE_OWNER)

            already_active = (
                service.active_revision_id is not None
                and str(service.active_revision_id) == str(revision_id)
            )

            # The deployment was created as a replacement for a specific
            # authoritative deployment. Never allow a stale attempt to activate
            # over a newer release that won the race while this worker was busy.
            # Once this exact revision is already authoritative, however, the
            # operation is an idempotent duplicate and the historical previous
            # pointer is no longer a conflict.
            if enforce_previous_deploy and not already_active:
                from services.lifecycle.authority import get_authoritative_deploy
                authoritative = get_authoritative_deploy(service)
                actual_previous = getattr(authoritative, "pk", None)
                if str(actual_previous or "") != str(expected_previous_deploy_id or ""):
                    logger.info(
                        "Refusing stale deploy activation: deploy=%s expected_previous=%s actual_previous=%s",
                        deploy_id,
                        expected_previous_deploy_id,
                        actual_previous,
                    )
                    return rejected(ActivationOutcome.ACTIVATION_CONFLICT)

            if allow_active_revision_replacement:
                expected_active_revision = str(expected_active_revision_id or "")
                actual_active_revision = str(service.active_revision_id or "")
                if not already_active and actual_active_revision != expected_active_revision:
                    logger.info(
                        "Refusing revision replacement after active revision changed: "
                        "deploy=%s expected_active_revision=%s actual_active_revision=%s",
                        deploy_id,
                        expected_active_revision,
                        actual_active_revision,
                    )
                    return rejected(ActivationOutcome.ACTIVATION_CONFLICT)
            elif service.active_revision_id is not None and not already_active:
                return rejected(ActivationOutcome.ACTIVATION_CONFLICT)

            activate_revision_locked(service, revision_id)

            # Service revisions/status are cached by the user-facing service
            # API. State changes performed with QuerySet.update() bypass ORM
            # signals, so invalidate after the transaction commits.
            user_id = service.user_id
            transaction.on_commit(
                lambda user_id=user_id: _invalidate_service_cache(user_id)
            )

            now = timezone.now()
            if service.status != sm.SERVICE_RUNNING:
                try:
                    sm.check_service_transition(service.status, sm.SERVICE_RUNNING)
                except sm.InvalidTransition as exc:
                    raise InvalidServiceStateError(
                        str(exc),
                        details={
                            "entity": "Service",
                            "service_id": service.pk,
                            "src": service.status,
                            "target": sm.SERVICE_RUNNING,
                            "allowed": list(exc.allowed),
                        },
                    ) from exc
                Service.objects.filter(pk=service.pk).update(
                    status=sm.SERVICE_RUNNING,
                    deployed_at=now,
                    deploy_started=None,
                    task_id=None,
                )

            updates = {
                "status": sm.DEPLOY_SUCCEEDED,
                **dict(update_fields or {}),
                "updated_at": now,
            }
            updates.setdefault("stage", "finished")
            updates.setdefault("progress", 100)
            updates.setdefault("completed_at", now)
            updates["worker_heartbeat_at"] = now
            updates["execution_task_id"] = ""
            Deploy.objects.filter(pk=deploy_id).update(**updates)

            release_id = getattr(deploy, "release_reference_id", None)
            if release_id:
                from deploy.models import Release
                previous_promoted = list(
                    Release.objects
                    .select_for_update()
                    .filter(service_id=service.pk, status="promoted")
                    .exclude(pk=release_id)
                )
                Release.objects.filter(
                    pk=release_id,
                    revision_id=revision_id,
                ).update(
                    status="promoted",
                    promoted_at=now,
                    retired_at=None,
                    updated_at=now,
                )
                if previous_promoted:
                    Release.objects.filter(
                        pk__in=[row.pk for row in previous_promoted]
                    ).update(
                        status="retired",
                        retired_at=now,
                        updated_at=now,
                    )

            if event_payload is not None:
                payload = dict(event_payload)
                payload.setdefault("event_id", str(uuid.uuid4()))
                payload.setdefault("deployment_id", str(deploy.pk))
                payload.setdefault("service_id", str(deploy.service_id))
                payload.setdefault("revision_id", str(revision_id))
                payload.setdefault("task_id", str(task_id or "system"))
                payload.setdefault("event_type", "deployment.finished.info")
                payload.setdefault("stage", "finished")
                payload.setdefault("level", "info")
                payload.setdefault("message", "Deployment completed successfully.")
                payload.setdefault("progress", 100)
                DeploymentEventOutbox.objects.create(
                    deployment_id=deploy_id,
                    service_id=str(deploy.service_id),
                    event_id=payload["event_id"],
                    event_type=str(payload["event_type"])[:128],
                    stage=str(payload["stage"])[:64],
                    level=str(payload["level"])[:16],
                    occurred_at=now,
                    payload=payload,
                )
            if outcome is not None:
                outcome["value"] = ActivationOutcome.ACTIVATED
            return True

    @classmethod
    def transition_deploy_system_terminal(
        cls,
        deploy_id: int,
        target: str,
        *,
        update_fields: Optional[dict] = None,
        event_payload: Optional[dict] = None,
        expected_execution_task_id: str | None = None,
        expected_lifecycle_generation: int | None = None,
        project_service: bool = True,
    ) -> bool:
        """Commit a monitor/operator terminal transition with a durable event."""
        from deploy.models import Deploy, DeploymentEventOutbox  # type: ignore
        from services.models import Service  # type: ignore

        with transaction.atomic():
            deploy = Deploy.objects.select_for_update().filter(pk=deploy_id).first()
            if deploy is None or sm.is_deploy_terminal(deploy.status):
                return False
            if (
                expected_execution_task_id is not None
                and str(deploy.execution_task_id or "")
                != str(expected_execution_task_id or "")
            ):
                return False
            if target != sm.DEPLOY_CANCELLED and deploy.cancel_requested:
                return False
            try:
                sm.check_deploy_transition(deploy.status, target)
            except sm.InvalidTransition as exc:
                raise InvalidServiceStateError(
                    str(exc),
                    details={
                        "entity": "Deploy",
                        "deploy_id": deploy_id,
                        "src": deploy.status,
                        "target": target,
                        "allowed": list(exc.allowed),
                    },
                ) from exc

            now = timezone.now()
            updates = {"status": target, **dict(update_fields or {}), "updated_at": now}
            updates.setdefault("completed_at", now)
            updates["worker_heartbeat_at"] = now
            updates["execution_task_id"] = ""
            Deploy.objects.filter(pk=deploy_id).update(**updates)

            if event_payload is not None:
                payload = dict(event_payload)
                payload.setdefault("event_id", str(uuid.uuid4()))
                payload.setdefault("deployment_id", str(deploy.pk))
                payload.setdefault("service_id", str(deploy.service_id))
                payload.setdefault("revision_id", str(getattr(deploy, "revision_id", "") or ""))
                payload.setdefault("task_id", "system")
                DeploymentEventOutbox.objects.create(
                    deployment_id=deploy_id,
                    service_id=str(deploy.service_id),
                    event_id=payload["event_id"],
                    event_type=str(payload.get("event_type") or f"deployment.{target}.info"),
                    stage=str(payload.get("stage") or target)[:64],
                    level=str(payload.get("level") or "info")[:16],
                    occurred_at=now,
                    payload=payload,
                )
            if target == sm.DEPLOY_CANCELLED:
                service = (
                    Service.objects.select_for_update()
                    .filter(pk=deploy.service_id)
                    .first()
                )
                if service is not None and (
                    expected_lifecycle_generation is None
                    or int(getattr(service, "lifecycle_generation", 0) or 0)
                    == int(expected_lifecycle_generation)
                ) and project_service:
                    cls._project_service_after_cancellation(
                        service,
                        task_id=str(deploy.execution_task_id or ""),
                        details=dict((event_payload or {}).get("details") or update_fields or {}),
                    )
            return True


    @classmethod
    def finalize_pending_cancellation(cls, deploy_id: int, *, message: str = "") -> bool:
        """Terminalize a pending deployment only when cancellation is durable."""
        from deploy.models import Deploy, DeploymentEventOutbox  # type: ignore
        with transaction.atomic():
            deploy = Deploy.objects.select_for_update().filter(pk=deploy_id).first()
            if deploy is None or deploy.status != sm.DEPLOY_PENDING or not deploy.cancel_requested:
                return False
            now = timezone.now()
            event_payload = {
                "event_id": str(uuid.uuid4()),
                "trace_id": str(deploy.pk),
                "deployment_id": str(deploy.pk),
                "service_id": str(deploy.service_id),
                "revision_id": str(getattr(deploy, "revision_id", "") or ""),
                "task_id": "",
                "event_type": "deployment.cancelled.warning",
                "stage": "cancelled",
                "level": "warning",
                "message": message or "Deployment cancelled before worker execution.",
                "progress": 100,
                "details": {"controlled_by": "scheduler", "pending_cancellation": True},
            }
            updates = {
                "status": sm.DEPLOY_CANCELLED,
                "stage": "cancelled",
                "progress": 100,
                "completed_at": now,
                "worker_heartbeat_at": now,
                "execution_task_id": "",
                "status_message": event_payload["message"],
                "updated_at": now,
            }
            Deploy.objects.filter(pk=deploy_id).update(**updates)
            DeploymentEventOutbox.objects.create(
                deployment_id=deploy_id,
                service_id=str(deploy.service_id),
                event_id=event_payload["event_id"],
                event_type=event_payload["event_type"],
                stage="cancelled",
                level="warning",
                occurred_at=now,
                payload=event_payload,
            )
            from services.models import Service
            service = (
                Service.objects.select_for_update()
                .filter(pk=deploy.service_id)
                .first()
            )
            cls._project_service_after_cancellation(
                service,
                task_id=str(deploy.execution_task_id or ""),
                details={"controlled_by": "scheduler"},
            )
            return True

    @classmethod
    def lock_and_get_deployment(
        cls,
        deploy_id: int,
        *,
        task_id: str | None = None,
        allow_owned_retry: bool = False,
    ):
        """
        Atomically:
          * Lock the Deploy + Service rows.
          * Validate Service is QUEUED.
          * Transition Service QUEUED -> DEPLOYING.
          * Transition Deploy PENDING -> RUNNING.
          * Return the locked Deploy (with select_related for service).

        Raises ``InvalidServiceStateError`` if any precondition fails.
        """
        from deploy.models import Deploy  # type: ignore
        from services.models import Service  # type: ignore
        from core.global_settings.config import SERVICE_STATUS_CHOICES  # type: ignore

        with transaction.atomic():
            try:
                deploy = (
                    Deploy.objects
                    .select_related("service", "service__plan", "service__network")
                    .select_for_update(of=("self", "service"))
                    .get(pk=deploy_id)
                )
            except Deploy.DoesNotExist as exc:
                raise InvalidServiceStateError(
                    f"Deploy ID {deploy_id} does not exist.",
                ) from exc

            service = deploy.service
            if task_id and getattr(service, "task_id", None) not in (None, "", task_id):
                raise InvalidServiceStateError(
                    f"Deploy ID {deploy_id} is owned by another task.",
                    details={
                        "deploy_id": deploy_id,
                        "service_id": service.pk,
                        "expected_task_id": task_id,
                        "actual_task_id": getattr(service, "task_id", None),
                    },
                )
            if deploy.execution_task_id and task_id and deploy.execution_task_id != task_id:
                raise InvalidServiceStateError(
                    f"Deploy ID {deploy_id} is owned by another execution task.",
                    details={
                        "deploy_id": deploy_id,
                        "expected_task_id": task_id,
                        "actual_task_id": deploy.execution_task_id,
                    },
                )
            from deploy.models import DeploymentStatusChoices  # type: ignore
            same_running_owner = (
                task_id
                and str(service.task_id or "") == str(task_id)
                and str(deploy.execution_task_id or "") == str(task_id)
                and service.status == SERVICE_STATUS_CHOICES.DEPLOYING
                and deploy.status == DeploymentStatusChoices.RUNNING
                and not deploy.cancel_requested
            )
            if same_running_owner:
                # Celery's explicit retries retain their own bounded retry
                # counter. A worker lost after late acknowledgement can be
                # redelivered with retries=0, so count those recoveries durably.
                recovery_attempts = int(getattr(deploy, "worker_recovery_attempts", 0) or 0)
                if not allow_owned_retry:
                    recovery_attempts += 1
                    Deploy.objects.filter(pk=deploy.pk).update(
                        worker_recovery_attempts=recovery_attempts,
                    )
                Deploy.objects.filter(pk=deploy.pk).update(
                    worker_heartbeat_at=timezone.now(),
                    stage="retrying",
                    status_message="Retrying a recoverable deployment operation.",
                    updated_at=timezone.now(),
                )
                deploy.refresh_from_db()
                deploy._worker_recovery_exhausted = recovery_attempts > 3
                return deploy

            if service.status != SERVICE_STATUS_CHOICES.QUEUED:
                raise InvalidServiceStateError(
                    f"Deploy aborted. Service status is {service.status}, "
                    f"expected QUEUED.",
                    details={
                        "service_id": service.pk,
                        "actual_status": service.status,
                        "expected_status": SERVICE_STATUS_CHOICES.QUEUED,
                    },
                )

            now = timezone.now()
            service.status = SERVICE_STATUS_CHOICES.DEPLOYING
            service.deploy_started = now
            if task_id:
                service.task_id = str(task_id)
                service.save(update_fields=["status", "deploy_started", "task_id"])
            else:
                service.save(update_fields=["status", "deploy_started"])

            from deploy.models import DeploymentStatusChoices  # type: ignore
            deploy.status = DeploymentStatusChoices.RUNNING
            deploy.started_at = now
            deploy.completed_at = None
            deploy.base_image_wait_started_at = None
            deploy.base_image_ready_at = None
            deploy.application_started_at = None
            deploy.worker_heartbeat_at = now
            deploy.execution_task_id = task_id or deploy.execution_task_id or ""
            deploy.stage = "starting"
            deploy.progress = 0
            deploy.worker_recovery_attempts = 0
            deploy.save(update_fields=[
                "status", "started_at", "completed_at",
                "base_image_wait_started_at", "base_image_ready_at",
                "application_started_at", "worker_heartbeat_at",
                "execution_task_id", "stage", "progress", "worker_recovery_attempts",
            ])

            logger.info(
                "StateManager.lock_and_get_deployment: deploy=%s service=%s",
                deploy.pk, service.pk,
                extra={"deploy_id": deploy.pk, "service_id": service.pk},
            )
            return deploy

    @classmethod
    def mark_service_running(
        cls, service_id: int, *, deployed_at=None,
    ) -> None:
        """Idempotent transition to RUNNING (skips if terminal/STOPPED)."""
        from services.models import Service  # type: ignore
        from core.global_settings.config import SERVICE_STATUS_CHOICES  # type: ignore

        with transaction.atomic():
            service = (
                Service.objects
                .select_for_update()
                .filter(pk=service_id)
                .first()
            )
            if service is None:
                return
            # Never overwrite a clean STOPPED.
            if service.status == SERVICE_STATUS_CHOICES.STOPPED:
                return
            # Idempotent: already running.
            if service.status == SERVICE_STATUS_CHOICES.RUNNING:
                return
            cls.transition_service(service_id, SERVICE_STATUS_CHOICES.RUNNING,
                                   update_fields={"deployed_at": deployed_at or timezone.now()})

    @classmethod
    def mark_service_stopped(cls, service_id: int) -> None:
        from services.models import Service  # type: ignore
        from core.global_settings.config import SERVICE_STATUS_CHOICES  # type: ignore

        with transaction.atomic():
            service = (
                Service.objects
                .select_for_update()
                .filter(pk=service_id)
                .first()
            )
            if service is None:
                return
            if service.status == SERVICE_STATUS_CHOICES.STOPPED:
                return  # idempotent
            if service.status != SERVICE_STATUS_CHOICES.STOPPING:
                logger.warning(
                    "StateManager.mark_service_stopped called on service %s "
                    "with status=%s (expected stopping); skipping",
                    service_id, service.status,
                )
                return
            cls.transition_service(service_id, SERVICE_STATUS_CHOICES.STOPPED)

    @classmethod
    def mark_service_failed(cls, service_id: int) -> None:
        """Transition to FAILED, but never overwrite STOPPED."""
        from services.models import Service  # type: ignore
        from core.global_settings.config import SERVICE_STATUS_CHOICES  # type: ignore

        with transaction.atomic():
            service = (
                Service.objects
                .select_for_update()
                .filter(pk=service_id)
                .first()
            )
            if service is None:
                return
            if service.status == SERVICE_STATUS_CHOICES.STOPPED:
                return  # do not overwrite a clean stop
            cls.transition_service(service_id, SERVICE_STATUS_CHOICES.FAILED)

    @classmethod
    def mark_deploy_succeeded(
        cls, deploy_id: int, *, message: str = "",
    ) -> None:
        from deploy.models import DeploymentStatusChoices  # type: ignore
        cls.transition_deploy_system_terminal(
            deploy_id,
            DeploymentStatusChoices.SUCCEEDED,
            update_fields={
                "stage": "finished",
                "progress": 100,
                "status_message": message or "Deployment completed successfully.",
                "error_message": "",
            },
            event_payload={
                "event_id": str(uuid.uuid4()),
                "trace_id": str(deploy_id),
                "event_type": "deployment.finished.info",
                "stage": "finished",
                "level": "info",
                "message": message or "Deployment completed successfully.",
                "progress": 100,
                "details": {"controlled_by": "system_terminal_helper"},
            },
        )

    @classmethod
    def mark_deploy_failed(
        cls, deploy_id: int, *, message: str = "",
        stage: str = "deployment_failed",
        details: Optional[dict] = None,
    ) -> None:
        from deploy.models import DeploymentStatusChoices  # type: ignore
        cls.transition_deploy_system_terminal(
            deploy_id,
            DeploymentStatusChoices.FAILED,
            update_fields={
                "stage": stage,
                "error_message": message,
                "status_message": "Deployment failed.",
            },
            event_payload={
                "event_id": str(uuid.uuid4()),
                "trace_id": str(deploy_id),
                "event_type": f"deployment.{stage}.error",
                "stage": stage,
                "level": "error",
                "message": message,
                "progress": 100,
                "details": {
                    "controlled_by": "system_terminal_helper",
                    **dict(details or {}),
                },
            },
        )

    @classmethod
    def mark_deploy_cancelled(cls, deploy_id: int, *, message: str = "") -> None:
        from deploy.models import DeploymentStatusChoices  # type: ignore
        cls.transition_deploy_system_terminal(
            deploy_id,
            DeploymentStatusChoices.CANCELLED,
            update_fields={
                "stage": "cancelled",
                "status_message": message or "Deployment cancelled.",
            },
            event_payload={
                "event_id": str(uuid.uuid4()),
                "trace_id": str(deploy_id),
                "event_type": "deployment.cancelled.warning",
                "stage": "cancelled",
                "level": "warning",
                "message": message or "Deployment cancelled.",
                "progress": 100,
                "details": {"controlled_by": "system_terminal_helper"},
            },
        )

    @classmethod
    def heartbeat_deploy(cls, deploy_id: int, *, task_id: str | None = None, stage: str | None = None) -> bool:
        """Refresh ownership heartbeat without changing terminal state."""
        from deploy.models import Deploy  # type: ignore

        now = timezone.now()
        filters = {"pk": deploy_id}
        if task_id:
            filters["execution_task_id"] = task_id
            filters["service__task_id"] = task_id
        updates = {"worker_heartbeat_at": now}
        if stage:
            updates["stage"] = stage[:64]
        updated = Deploy.objects.filter(**filters).exclude(
            status__in=(sm.DEPLOY_SUCCEEDED, sm.DEPLOY_FAILED, sm.DEPLOY_CANCELLED, sm.DEPLOY_ROLLED_BACK)
        ).update(**updates)
        return bool(updated)

    @classmethod
    def transition_deploy_if_owned(
        cls,
        deploy_id: int,
        target: str,
        *,
        task_id: str | None = None,
        update_fields: Optional[dict] = None,
        terminal: bool = False,
        event_payload: Optional[dict] = None,
    ) -> bool:
        """Transition a deployment only while ``task_id`` still owns it.

        The ownership check, cancellation fence, transition validation, and
        write happen under one row lock.  This is the state-manager primitive
        used by the application-layer lifecycle adapter; callers must not
        perform a separate read-then-write ownership check.
        """
        from deploy.models import Deploy  # type: ignore

        if terminal and not task_id:
            # Every terminal mutation must be associated with an execution
            # owner. An unowned caller may create diagnostics or intents, but
            # it cannot commit a deployment terminal state.
            return False

        with transaction.atomic():
            deploy = (
                Deploy.objects
                .select_related("service")
                .select_for_update()
                .filter(pk=deploy_id)
                .first()
            )
            if deploy is None:
                return False
            if task_id and deploy.execution_task_id != task_id:
                return False
            if terminal and sm.is_deploy_terminal(deploy.status):
                return False

            service = None
            if terminal:
                from services.models import Service  # type: ignore
                service = Service.objects.select_for_update().filter(pk=deploy.service_id).first()
                # A newer activation means this deployment attempt has already
                # been superseded. A stale worker may still write diagnostics,
                # but it must not become the authoritative terminal outcome.
                if (
                    target == sm.DEPLOY_SUCCEEDED
                    and service is not None
                    and service.active_revision_id is not None
                    and str(service.active_revision_id) != str(deploy.revision_id or "")
                ):
                    return False

            effective_target = target
            effective_updates = dict(update_fields or {})
            if target != sm.DEPLOY_CANCELLED and deploy.cancel_requested:
                effective_target = sm.DEPLOY_CANCELLED
                effective_updates.update(
                    {
                        "stage": "cancelled",
                        "status_message": (
                            str(effective_updates.get("status_message") or "").strip()
                            or str(deploy.status_message or "").strip()
                            or "Deployment cancelled by the user."
                        ),
                        "error_message": "",
                    }
                )

            try:
                sm.check_deploy_transition(deploy.status, effective_target)
            except sm.InvalidTransition as exc:
                raise InvalidServiceStateError(
                    str(exc),
                    details={
                        "entity": "Deploy",
                        "deploy_id": deploy_id,
                        "src": deploy.status,
                        "target": effective_target,
                        "allowed": list(exc.allowed),
                    },
                ) from exc

            updates = {"status": effective_target, **effective_updates}
            if terminal and event_payload and effective_target != target:
                event_payload = {
                    **event_payload,
                    "event_type": "deployment.cancelled.warning",
                    "stage": "cancelled",
                    "level": "warning",
                    "message": (
                        str(effective_updates.get("status_message") or "").strip()
                        or "Deployment cancelled by the user."
                    ),
                    "progress": 100,
                    "details": {
                        **dict(event_payload.get("details") or {}),
                        "cancellation_won_race": True,
                    },
                }
            now = timezone.now()
            if effective_target == sm.DEPLOY_RUNNING:
                updates.setdefault("started_at", now)
            elif terminal or effective_target in (
                sm.DEPLOY_SUCCEEDED,
                sm.DEPLOY_FAILED,
                sm.DEPLOY_CANCELLED,
                sm.DEPLOY_ROLLED_BACK,
            ):
                updates.setdefault("completed_at", now)
                updates["worker_heartbeat_at"] = now
                updates["execution_task_id"] = ""

            Deploy.objects.filter(pk=deploy_id).update(**updates)
            if terminal and event_payload:
                from deploy.models import DeploymentEventOutbox  # type: ignore
                DeploymentEventOutbox.objects.create(
                    deployment_id=deploy_id,
                    service_id=str(deploy.service_id),
                    event_id=event_payload.get("event_id") or None,
                    event_type=str(event_payload.get("event_type") or "deployment.terminal"),
                    stage=str(event_payload.get("stage") or effective_target)[:64],
                    level=str(event_payload.get("level") or "info")[:16],
                    occurred_at=timezone.now(),
                    payload=event_payload,
                )
            if terminal and effective_target == sm.DEPLOY_CANCELLED and service is not None:
                cls._project_service_after_cancellation(
                    service,
                    task_id=task_id,
                    details=dict(event_payload.get("details") or {}) if event_payload else effective_updates,
                )
            logger.info(
                "StateManager: owned deploy %s %s -> %s",
                deploy_id,
                deploy.status,
                effective_target,
                extra={
                    "entity": "Deploy",
                    "deploy_id": deploy_id,
                    "src": deploy.status,
                    "dst": effective_target,
                    "task_id": task_id,
                },
            )
            return True

    @classmethod
    def mark_deploy_retry_pending(
        cls,
        deploy_id: int,
        *,
        task_id: str,
        message: str,
        error_message: str = "",
        stage: str = "retry_pending",
        update_fields: Optional[dict] = None,
        event_payload: Optional[dict] = None,
    ) -> bool:
        """Keep a recoverable attempt RUNNING while preserving its execution owner.

        The same Celery task may reclaim this deployment on retry. If cancellation
        won the race, this method commits a complete CANCELLED terminal event
        instead of leaving a terminal row with an owner token or no outbox event.
        """
        from deploy.models import Deploy, DeploymentEventOutbox
        from services.models import Service

        owner = str(task_id or "")
        if not owner:
            return False

        with transaction.atomic():
            deploy = (
                Deploy.objects.select_for_update()
                .filter(pk=deploy_id)
                .first()
            )
            if (
                deploy is None
                or sm.is_deploy_terminal(deploy.status)
                or str(deploy.execution_task_id or "") != owner
            ):
                return False

            service = (
                Service.objects.select_for_update()
                .filter(pk=deploy.service_id)
                .first()
            )
            if service is None or str(service.task_id or "") != owner:
                return False

            now = timezone.now()
            cancelled = bool(deploy.cancel_requested)
            target = sm.DEPLOY_CANCELLED if cancelled else sm.DEPLOY_RUNNING
            if not cancelled:
                if deploy.status not in (sm.DEPLOY_PENDING, sm.DEPLOY_RUNNING):
                    return False
                safe_stage = str(stage or "retry_pending")[:64]
                safe_message = str(message or "A temporary deployment failure occurred; retry is pending.")[:500]
                allowed_metadata = {
                    "reconciliation_required",
                    "cleanup_status",
                    "cleanup_failures",
                    "health_status",
                    "container_status",
                    "image_status",
                    "volume_status",
                    "network_status",
                }
                metadata = {
                    key: value
                    for key, value in dict(update_fields or {}).items()
                    if key in allowed_metadata
                }
                updates = {
                    **metadata,
                    "status": target,
                    "stage": safe_stage,
                    "status_message": safe_message,
                    "error_message": str(error_message or "")[:1000],
                    "worker_heartbeat_at": now,
                    "updated_at": now,
                }
                Deploy.objects.filter(pk=deploy_id).update(**updates)
                payload = dict(event_payload or {})
                payload.setdefault("event_id", str(uuid.uuid4()))
                payload.setdefault("trace_id", str(deploy_id))
                payload.setdefault("deployment_id", str(deploy_id))
                payload.setdefault("service_id", str(deploy.service_id))
                payload.setdefault("revision_id", str(deploy.revision_id or ""))
                payload.setdefault("task_id", owner)
                payload.setdefault("event_type", "deployment.retry_pending.warning")
                payload.setdefault("stage", safe_stage)
                payload.setdefault("level", "warning")
                payload.setdefault("message", safe_message)
                payload.setdefault("progress", int(deploy.progress or 0))
                payload.setdefault("details", {"recoverable": True, "retry_pending": True})
                DeploymentEventOutbox.objects.create(
                    deployment_id=deploy_id,
                    service_id=str(deploy.service_id),
                    event_id=payload["event_id"],
                    event_type=str(payload["event_type"])[:128],
                    stage=str(payload["stage"])[:64],
                    level=str(payload["level"])[:16],
                    occurred_at=now,
                    payload=payload,
                )
                return True

            cancellation_message = (
                str(deploy.status_message or "").strip()
                or str(deploy.error_message or "").strip()
                or "Deployment cancelled by the user."
            )[:500]
            payload = dict(event_payload or {})
            payload.update({
                "event_id": str(payload.get("event_id") or uuid.uuid4()),
                "trace_id": str(payload.get("trace_id") or deploy_id),
                "deployment_id": str(deploy_id),
                "service_id": str(deploy.service_id),
                "revision_id": str(deploy.revision_id or ""),
                "task_id": owner,
                "event_type": "deployment.cancelled.warning",
                "stage": "cancelled",
                "level": "warning",
                "message": cancellation_message,
                "progress": 100,
                "details": {
                    **dict(payload.get("details") or {}),
                    "cancellation_won_retry_race": True,
                },
            })
            # Reuse the same owned terminal transition as ordinary cancellation
            # so Service.status/desired_state are projected atomically as well.
            return cls.transition_deploy_if_owned(
                deploy_id,
                sm.DEPLOY_CANCELLED,
                task_id=owner,
                update_fields={
                    "stage": "cancelled",
                    "progress": 100,
                    "status_message": cancellation_message,
                    "error_message": "",
                },
                terminal=True,
                event_payload=payload,
            )

    @classmethod
    def transition_deploy_terminal_if_owned(
        cls,
        deploy_id: int,
        target: str,
        *,
        task_id: str | None = None,
        update_fields: Optional[dict] = None,
        event_payload: Optional[dict] = None,
    ) -> bool:
        """Commit a terminal transition only while this worker still owns the deploy."""
        return cls.transition_deploy_if_owned(
            deploy_id,
            target,
            task_id=task_id,
            update_fields=update_fields,
            terminal=True,
            event_payload=event_payload,
        )


__all__ = ["StateManager"]
