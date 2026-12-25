"""Database deployment task handler implementation.

The Celery entrypoint remains in tasks.py with the established task name,
signature, retry configuration and queue semantics. This module owns the
database-specific claim, execution, terminal-state and event workflows.
"""
from __future__ import annotations

import logging
import traceback
import uuid

from django.db import transaction
from django.utils import timezone

from core.global_settings.config import SERVICE_STATUS_CHOICES
from deploy.models import Deploy, DeploymentStatusChoices
from deployments.common.exceptions import (
    DeploymentCancelled,
    DeploymentError,
    DeploymentValidationError,
    InvalidServiceStateError,
    StaleDeploymentWorkerError,
)
from deployments.common.retry import is_retryable_exception
from deployments.core.db_deployer import DB_PLATFORMS, DBDeployer, validate_db_config
from deployments.core.state.locks import acquire_service_deployment_lock
from deployments.core.state.manager import StateManager
from services.models import Service
from services.revisioning import ensure_revision_for_deploy, mark_revision_failed

from ..db_deploy_config import _build_db_cfg, _resolve_platform

logger = logging.getLogger(__name__)


def _create_deploy_log(
    deploy: Deploy,
    stage: str,
    message: str,
    *,
    level: str = "info",
    event_type: str = "deployment.db",
    progress: int | None = None,
    details: dict | None = None,
    exception_type: str = "",
    traceback_str: str = "",
) -> None:
    """
    Write a DeployLog row on the dedicated log database.

    Uses raw IDs (not FK objects) because DeployLog lives on a separate
    database alias and Django's router would refuse FK objects.
    """
    try:
        from deployments.core.sink import DBAndChannelEventSink
        from deployments.core.types import DeploymentEvent

        event_details = dict(details or {})
        event_details["event_type"] = event_type
        if exception_type:
            event_details["exception_type"] = exception_type
        if traceback_str:
            event_details["traceback"] = traceback_str

        DBAndChannelEventSink(deploy.pk)(
            DeploymentEvent(
                stage=stage,
                message=message,
                level=level,
                progress=progress,
                details=event_details,
            )
        )
    except Exception:
        logger.exception(
            "Failed to write DeployLog for deploy %s stage=%s", deploy.pk, stage
        )

def _mark_success(
    deploy: Deploy,
    service: Service,
    result_message: str,
    *,
    task_id: str | None = None,
    expected_lifecycle_generation: int | None = None,
    expected_previous_deploy_id: str | None = None,
) -> None:
    message = result_message or "Database deployed successfully."
    event_payload = {
        "event_id": str(uuid.uuid4()),
        "trace_id": str(deploy.pk),
        "deployment_id": str(deploy.pk),
        "service_id": str(deploy.service_id),
        "revision_id": str(getattr(deploy, "revision_id", "") or ""),
        "task_id": str(task_id or "system"),
        "event_type": "deployment.finished.info",
        "stage": "finished",
        "level": "info",
        "message": message,
        "progress": 100,
        "details": {"runtime": "database", "controlled_by": "db_deployer"},
    }

    activation_outcome: dict[str, str] = {}
    committed = StateManager.activate_revision_and_succeed(
        deploy.pk,
        deploy.revision_id,
        task_id=task_id,
        expected_lifecycle_generation=(
            int(deploy.expected_lifecycle_generation)
            if deploy.expected_lifecycle_generation is not None
            else expected_lifecycle_generation
        ),
        expected_previous_deploy_id=expected_previous_deploy_id,
        enforce_previous_deploy=True,
        expected_active_revision_id=str(deploy.expected_active_revision_id or ""),
        allow_active_revision_replacement=True,
        outcome=activation_outcome,
        update_fields={
            "stage": "finished",
            "progress": 100,
            "status_message": message,
            "error_message": "",
        },
        event_payload=event_payload,
    )
    if not committed:
        outcome = activation_outcome.get("value")
        if outcome == "cancelled":
            StateManager.transition_deploy_system_terminal(
                deploy.pk,
                DeploymentStatusChoices.CANCELLED,
                update_fields={
                    "stage": "cancelled",
                    "progress": 100,
                    "status_message": "Database deployment cancelled before activation.",
                    "reconciliation_required": True,
                },
                expected_execution_task_id=str(task_id or ""),
                project_service=True,
                event_payload={
                    **event_payload,
                    "event_type": "deployment.cancelled.warning",
                    "stage": "cancelled",
                    "level": "warning",
                    "message": "Database deployment cancelled before activation.",
                    "details": {"runtime": "database", "activation_outcome": outcome},
                },
            )
        elif outcome == "activation_conflict":
            StateManager.transition_deploy_system_terminal(
                deploy.pk,
                DeploymentStatusChoices.FAILED,
                update_fields={
                    "stage": "activation_conflict",
                    "progress": 100,
                    "status_message": "Database deployment completed but activation was fenced by a newer service state.",
                    "error_message": "Active revision or authoritative deployment changed before activation.",
                    "reconciliation_required": True,
                },
                expected_execution_task_id=str(task_id or ""),
                project_service=False,
                event_payload={
                    **event_payload,
                    "event_type": "deployment.activation_conflict.error",
                    "stage": "activation_conflict",
                    "level": "error",
                    "message": "Database deployment completed but activation was fenced by a newer service state.",
                    "details": {"runtime": "database", "activation_outcome": outcome},
                },
            )
        logger.info("Refused DB deploy success for deploy=%s outcome=%s", deploy.pk, outcome)
        return

    logger.info("DB deploy succeeded: deploy=%s service=%s", deploy.pk, service.pk)

def _mark_failure(
    deploy: Deploy, service: Service, message: str, *,
    stage: str = "deployment_failed",
    details: dict | None = None, tb: str = "", task_id: str | None = None,
) -> None:
    event_details = {
        "runtime": "database",
        "controlled_by": "db_deployer",
        **dict(details or {}),
    }
    if tb:
        event_details["traceback"] = tb

    event_payload = {
        "event_id": str(uuid.uuid4()),
        "trace_id": str(deploy.pk),
        "deployment_id": str(deploy.pk),
        "service_id": str(deploy.service_id),
        "revision_id": str(getattr(deploy, "revision_id", "") or ""),
        "task_id": str(task_id or "system"),
        "event_type": f"deployment.{stage}.error",
        "stage": stage,
        "level": "error",
        "message": message,
        "progress": 100,
        "details": event_details,
    }

    target_status = (
        DeploymentStatusChoices.CANCELLED
        if str(stage or "").strip().lower() == "cancelled"
        else DeploymentStatusChoices.FAILED
    )
    status_message = (
        "Database deployment cancelled."
        if target_status == DeploymentStatusChoices.CANCELLED
        else "Database deployment failed."
    )
    committed = (
        StateManager.transition_deploy_terminal_if_owned(
            deploy.pk,
            target_status,
            task_id=task_id,
            update_fields={
                "stage": stage,
                "cancel_requested": target_status == DeploymentStatusChoices.CANCELLED,
                "error_message": "" if target_status == DeploymentStatusChoices.CANCELLED else message,
                "status_message": status_message,
                "progress": 100,
            },
            event_payload=event_payload,
        )
        if task_id
        else StateManager.transition_deploy_system_terminal(
            deploy.pk,
            target_status,
            update_fields={
                "stage": stage,
                "cancel_requested": target_status == DeploymentStatusChoices.CANCELLED,
                "error_message": "" if target_status == DeploymentStatusChoices.CANCELLED else message,
                "status_message": status_message,
                "progress": 100,
            },
            event_payload=event_payload,
        )
    )

    if not committed:
        logger.info("Ignoring stale/unowned DB deploy failure for deploy=%s", deploy.pk)
        return

    if getattr(deploy, "revision_id", None):
        try:
            mark_revision_failed(deploy.revision_id)
        except Exception:
            logger.exception("Failed to mark DB revision %s as failed", deploy.revision_id)

    if service.status not in (SERVICE_STATUS_CHOICES.STOPPED, SERVICE_STATUS_CHOICES.FAILED):
        StateManager.transition_service(
            service.pk,
            (
                SERVICE_STATUS_CHOICES.STOPPED
                if target_status == DeploymentStatusChoices.CANCELLED
                else SERVICE_STATUS_CHOICES.FAILED
            ),
            update_fields={"deploy_started": None, "task_id": None},
        )

    logger.warning(
        "DB deploy failed: deploy=%s service=%s stage=%s msg=%s",
        deploy.pk, service.pk, stage, message,
    )

def _lock_for_db_deploy(
    deploy_id: str | int,
    *,
    task_id: str | None = None,
    allow_owned_retry: bool = False,
) -> tuple[Deploy, Service] | None:
    """
    Transition Service QUEUED -> DEPLOYING and Deploy -> RUNNING under
    row locks.

    IDEMPOTENCY FIX: previously accepted DEPLOYING (re-entry), which
    meant duplicate Celery delivery would forcefully remove + recreate
    the container, causing downtime and potential data corruption.
    Now strictly requires QUEUED — duplicates no-op cleanly.
    """
    with transaction.atomic():
        try:
            deploy = (
                Deploy.objects.select_related(
                    "service", "service__plan", "service__network",
                )
                .select_for_update(of=("self", "service"))
                .get(pk=deploy_id)
            )
        except Deploy.DoesNotExist:
            logger.error("run_db_deploy: Deploy %s does not exist", deploy_id)
            return None

        service = deploy.service
        if service is None:
            logger.error("run_db_deploy: Deploy %s has no service", deploy_id)
            return None

        expected_generation = getattr(deploy, "expected_lifecycle_generation", None)
        if expected_generation is None or int(service.lifecycle_generation or 0) != int(expected_generation):
            StateManager.transition_deploy_system_terminal(
                deploy.pk,
                DeploymentStatusChoices.CANCELLED,
                update_fields={
                    "stage": "stale_intent",
                    "progress": 100,
                    "status_message": "Database deployment was superseded by a newer service lifecycle intent.",
                    "reconciliation_required": True,
                },
                project_service=False,
                event_payload={
                    "event_id": str(uuid.uuid4()),
                    "trace_id": str(deploy.pk),
                    "deployment_id": str(deploy.pk),
                    "service_id": str(deploy.service_id),
                    "revision_id": str(deploy.revision_id or ""),
                    "task_id": str(task_id or ""),
                    "event_type": "deployment.cancelled.warning",
                    "stage": "stale_intent",
                    "level": "warning",
                    "message": "Database deployment was superseded by a newer service lifecycle intent.",
                    "progress": 100,
                    "details": {
                        "expected_lifecycle_generation": expected_generation,
                        "actual_lifecycle_generation": int(service.lifecycle_generation or 0),
                    },
                },
            )
            return None

        expected_owner = str(task_id or "")
        if expected_owner and deploy.execution_task_id not in ("", expected_owner):
            logger.info("run_db_deploy: skipping deploy=%s — stale task owner %s (current=%s)", deploy_id, expected_owner, deploy.execution_task_id)
            return None
        if expected_owner and service.task_id not in (None, "", expected_owner):
            logger.info("run_db_deploy: skipping deploy=%s — service task owner mismatch", deploy_id)
            return None

        # Normal deliveries are allowed to claim only QUEUED work. A Celery
        # retry is different: it reuses the same task id and must be allowed to
        # resume the RUNNING deployment it already owns. Fresh duplicate task
        # deliveries still fail this ownership check and are ignored.
        owned_retry = (
            allow_owned_retry
            and service.status == SERVICE_STATUS_CHOICES.DEPLOYING
            and deploy.status == DeploymentStatusChoices.RUNNING
            and expected_owner
            and deploy.execution_task_id == expected_owner
            and service.task_id == expected_owner
        )
        if owned_retry:
            deploy.worker_heartbeat_at = timezone.now()
            deploy.stage = "retrying"
            deploy.status_message = "Retrying a recoverable database deployment operation."
            deploy.save(update_fields=["worker_heartbeat_at", "stage", "status_message", "updated_at"])
            deploy.refresh_from_db()
            return deploy, service

        same_running_owner = (
            expected_owner
            and service.status == SERVICE_STATUS_CHOICES.DEPLOYING
            and deploy.status == DeploymentStatusChoices.RUNNING
            and deploy.execution_task_id == expected_owner
            and service.task_id == expected_owner
            and not deploy.cancel_requested
        )
        if same_running_owner:
            deploy.worker_recovery_attempts = int(deploy.worker_recovery_attempts or 0) + 1
            deploy.worker_heartbeat_at = timezone.now()
            deploy.stage = "retrying"
            deploy.status_message = "Recovering a database deployment after worker interruption."
            deploy.save(update_fields=[
                "worker_recovery_attempts", "worker_heartbeat_at", "stage",
                "status_message", "updated_at",
            ])
            service._worker_recovery_exhausted = deploy.worker_recovery_attempts > 3
            deploy._worker_recovery_exhausted = service._worker_recovery_exhausted
            return deploy, service

        if service.status != SERVICE_STATUS_CHOICES.QUEUED:
            logger.info(
                "run_db_deploy: skipping deploy=%s — service status is %s "
                "(expected QUEUED). Duplicate delivery or stale task.",
                deploy_id, service.status,
            )
            return None

        if deploy.status == DeploymentStatusChoices.RUNNING:
            logger.info(
                "run_db_deploy: skipping deploy=%s — deploy already RUNNING. "
                "Duplicate delivery.",
                deploy_id,
            )
            return None

        now = timezone.now()
        StateManager.transition_service(
            service.pk, SERVICE_STATUS_CHOICES.DEPLOYING,
            update_fields={"deploy_started": now, "task_id": str(task_id or "")},
        )
        deploy.execution_task_id = str(task_id) if task_id else ""
        deploy.worker_recovery_attempts = 0
        StateManager.transition_deploy(
            deploy.pk, DeploymentStatusChoices.RUNNING,
            update_fields={
                "started_at": now, "worker_heartbeat_at": now,
                "execution_task_id": str(task_id or ""),
                "stage": "starting", "progress": 5,
                "status_message": "Database deployment in progress.",
                "worker_recovery_attempts": 0,
            },
        )
        deploy.refresh_from_db()
        return deploy, service

def _run_db_deploy_locked(self, deploy_id: str | int, force_reinit: bool = False) -> None:
    """Execute a database-platform deployment via DBDeployer.

    Parameters
    ----------
    force_reinit : bool, default False
        If True, wipe every named Docker volume bound to this DB before
        starting, so the database reinitialises from scratch.  Use this
        when a previous deploy failed mid-init and left corrupt data.
    """
    logger.info(
        "run_db_deploy started for deploy_id=%s force_reinit=%s",
        deploy_id, force_reinit,
    )

    locked = _lock_for_db_deploy(
        deploy_id,
        task_id=str(self.request.id),
        allow_owned_retry=bool(getattr(self.request, "retries", 0)),
    )
    if locked is None:
        return

    deploy, service = locked
    if getattr(deploy, "_worker_recovery_exhausted", False):
        committed = StateManager.transition_deploy_system_terminal(
            deploy.pk,
            DeploymentStatusChoices.FAILED,
            update_fields={
                "stage": "worker_recovery_exhausted",
                "progress": 100,
                "status_message": "Database deployment recovery limit was exceeded.",
                "error_message": "The worker repeatedly exited before completing the deployment.",
                "reconciliation_required": True,
                "cleanup_status": "pending",
            },
            expected_execution_task_id=str(self.request.id),
            expected_lifecycle_generation=deploy.expected_lifecycle_generation,
            project_service=False,
        )
        if committed:
            try:
                StateManager.transition_service(
                    service.pk,
                    SERVICE_STATUS_CHOICES.FAILED,
                    update_fields={"task_id": None, "deploy_started": None},
                    expected_lifecycle_generation=deploy.expected_lifecycle_generation,
                )
            except InvalidServiceStateError:
                logger.info("Service projection changed during exhausted DB worker recovery deploy=%s", deploy.pk)
        return
    deploy = ensure_revision_for_deploy(deploy)
    deploy.refresh_from_db(fields=["revision"])
    service = Service.objects.select_related("plan", "network").get(pk=service.pk)
    container_name = service.get_docker_service_name()
    platform = _resolve_platform(deploy)


    if platform not in DB_PLATFORMS:
        msg = (
            f"Platform '{platform}' is not a supported DB platform. "
            f"Supported: {sorted(DB_PLATFORMS)}"
        )
        _mark_failure(deploy, service, msg, stage="validation")
        return

    if getattr(deploy, "cancel_requested", False):
        _mark_failure(
            deploy, service,
            "Deployment cancelled before execution.",
            stage="cancelled",
        )
        StateManager.transition_service(
            service.pk, SERVICE_STATUS_CHOICES.STOPPED,
            update_fields={"task_id": None, "deploy_started": None},
        )
        return

    # A queued task can outlive the account credit that authorized its API
    # request. Refuse to launch Docker workloads when that credit is gone.
    from services.billing import service_has_start_credit
    if not service_has_start_credit(service):
        message = "The service owner has no available credit. Add credit before starting this paid service."
        _mark_failure(
            deploy,
            service,
            message,
            stage="billing",
            details={
                "error_code": "INSUFFICIENT_BALANCE",
                "reason": "insufficient_balance",
            },
            task_id=str(self.request.id),
        )
        raise DeploymentValidationError(
            message,
            stage="billing",
            code="INSUFFICIENT_BALANCE",
            user_message=message,
            details={"service_id": str(service.pk)},
        )

    cfg = _build_db_cfg(deploy, service)

    errors = validate_db_config(platform, cfg)
    if errors:
        safe_keys = sorted(str(k) for k in cfg.keys())
        logger.warning(
            "DB validation failed for deploy=%s platform=%s config_keys=%s errors=%s",
            deploy.pk, platform, safe_keys, errors,
        )
        msg = "DB config validation failed: " + "; ".join(errors)
        _mark_failure(
            deploy, service, msg, stage="validation",
            details={"errors": errors, "config_keys": safe_keys},
        )
        return

    if force_reinit:
        _create_deploy_log(
            deploy, stage="volume_creation",
            message=(
                "Force-reinit requested — wiping data volumes so the "
                "database will reinitialise from scratch. ALL DATA IN "
                "THE DB VOLUMES WILL BE LOST."
            ),
            progress=15,
            level="warning",
            details={"platform": platform, "container": container_name},
        )

    _create_deploy_log(
        deploy, stage="validation",
        message=f"Config validated for platform '{platform}'.",
        progress=10,
        details={"platform": platform, "container": container_name},
    )

    event_sink = None
    try:
        try:
            from deployments.core.sink import DBAndChannelEventSink
        except ImportError:
            from deploy.sink import DBAndChannelEventSink  # type: ignore
        event_sink = DBAndChannelEventSink(deploy.pk)
    except Exception:
        logger.exception("Event sink unavailable for deploy %s", deploy.pk)

    # Acquire the per-service advisory lock so duplicate delivery of
    # this task cannot race with itself even if the row-lock check above
    # somehow passes (e.g. the original task crashed after releasing
    # the row but before completing Docker work).
    try:
        with acquire_service_deployment_lock(service.pk) as deployment_lock:
            expected_generation = int(deploy.expected_lifecycle_generation)
            expected_revision = str(deploy.expected_active_revision_id or "")

            def ownership_check() -> bool:
                if not deployment_lock.assert_held():
                    return False
                current_intent = Service.objects.filter(pk=service.pk).values(
                    "lifecycle_generation", "active_revision_id", "desired_state"
                ).first()
                if (
                    not current_intent
                    or int(current_intent["lifecycle_generation"] or 0) != expected_generation
                    or str(current_intent["active_revision_id"] or "") != expected_revision
                    or str(current_intent["desired_state"] or "").lower() != "running"
                ):
                    return False
                return StateManager.heartbeat_deploy(
                    deploy.pk,
                    task_id=str(self.request.id),
                    stage="database",
                )

            def cancel_check() -> bool:
                if not deployment_lock.assert_held():
                    return True
                current = Deploy.objects.filter(pk=deploy.pk).values(
                    "cancel_requested", "status"
                ).first()
                return bool(
                    current is None
                    or current["cancel_requested"]
                    or current["status"] == DeploymentStatusChoices.CANCELLED
                )

            result = DBDeployer().deploy(
                container_name=container_name,
                platform=platform,
                cfg=cfg,
                event_sink=event_sink,
                deployment_id=str(deploy.pk),
                service_id=str(service.pk),
                force_reinit=force_reinit,
                cancel_check=cancel_check,
                ownership_check=ownership_check,
            )
    except StaleDeploymentWorkerError:
        logger.warning(
            "DB deployment worker lost ownership; refusing terminal mutation for deploy=%s.",
            deploy.pk,
        )
        return
    except DeploymentCancelled as exc:
        _mark_failure(
            deploy,
            service,
            str(exc) or "Database deployment was cancelled.",
            stage="cancelled",
            details=dict(getattr(exc, "details", {}) or {}),
            task_id=str(self.request.id),
        )
        return
    except Exception as exc:
        tb = traceback.format_exc()
        logger.exception(
            "DBDeployer raised for deploy=%s container=%s",
            deploy.pk, container_name,
        )
        # Use the unified retryability predicate.
        if (
            self.request.retries < self.max_retries
            and is_retryable_exception(
                exc,
                recoverable_types=(DeploymentError,),
                transient_markers=(
                    "timeout", "connection", "temporarily", "unavailable",
                    "network", "docker", "apierror", "servererror",
                ),
            )
        ):
            logger.warning(
                "Retrying run_db_deploy (attempt %s) for deploy=%s: %s",
                self.request.retries + 1, deploy.pk, exc,
            )
            raise self.retry(exc=exc)

        _mark_failure(
            deploy, service,
            str(exc) or "Unexpected error during database deployment.",
            stage=getattr(exc, "stage", "deployment_failed"),
            details={"error": str(exc)}, tb=tb, task_id=str(self.request.id),
        )
        return

    if result.success:
        _mark_success(
            deploy,
            service,
            result.message,
            task_id=str(self.request.id),
            expected_lifecycle_generation=(
                int(deploy.expected_lifecycle_generation)
                if deploy.expected_lifecycle_generation is not None
                else None
            ),
            expected_previous_deploy_id=(
                str(getattr(deploy, "previous_deploy_id", "") or "") or None
            ),
        )
    else:
        failure_message = (
            result.message
            or result.error
            or "Database deployment failed."
        )
        result_details = result.details or {}

        # A registry/Docker pull failure can be transient (for example mirror
        # DNS timeout or HTTP 5xx). Retry only when the normalized result says
        # it is safe to do so. The owned-retry path above permits the same
        # Celery task to resume the RUNNING Deploy without admitting duplicates.
        if (
            bool(result_details.get("retryable"))
            and self.request.retries < self.max_retries
        ):
            logger.warning(
                "Retrying transient DB deployment failure for deploy=%s on attempt %s/%s: %s",
                deploy.pk,
                self.request.retries + 1,
                self.max_retries,
                failure_message,
            )
            retry_error = DeploymentError(
                failure_message,
                stage=str(result_details.get("stage") or "image_pull"),
                code=str(result_details.get("reason_code") or "DATABASE_DEPLOYMENT_TRANSIENT_FAILURE").upper(),
                category="transient_infrastructure",
                recoverable=True,
                user_message=failure_message,
                details=result_details,
            )
            raise self.retry(exc=retry_error, countdown=self.default_retry_delay)

        _mark_failure(
            deploy,
            service,
            failure_message,
            stage=str(result_details.get("stage") or "deployment_failed"),
            details=result_details,
        )
        # Celery's success callback is the coordinator's "dependency succeeded"
        # signal. A DB deployment that returned a terminal failure result must
        # therefore fail at the task boundary so link_error invokes
        # application_service_failed instead of advance_application_service.
        raise DeploymentError(
            failure_message,
            stage=str(result_details.get("stage") or "deployment_failed"),
            code="DATABASE_DEPLOYMENT_FAILED",
            user_message=failure_message,
            details=result_details,
        )

__all__ = [
    "_create_deploy_log",
    "_mark_success",
    "_mark_failure",
    "_lock_for_db_deploy",
    "_run_db_deploy_locked",
]
