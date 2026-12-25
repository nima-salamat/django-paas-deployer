"""
deployments/celery/tasks.py
---------------------------
Celery entry-points for the deployment subsystem.

Tasks
-----
deploy          App / zip pipeline (DeployService).  Redirects DB platforms
                to run_db_deploy so a mis-routed message never builds a zip.
stop            Container stop pipeline (StopService).
run_db_deploy   Database-platform pipeline (DBDeployer).  No zip, no
                Dockerfile — credentials from Deploy.config + Service metadata.
monitor_services  Periodic reconciler (re-exported from .schedules).

Key changes vs. legacy:
  * Uses the unified ``deployments.common.parse_config`` (was a triplicate copy).
  * Uses the unified exception hierarchy from
    ``deployments.common.exceptions`` (was two parallel hierarchies that
    silently missed each other in ``except`` clauses).
  * ``deploy`` retry now respects the ``recoverable`` flag on
    ``DeploymentError`` subclasses — known-permanent errors are not retried.
  * ``run_db_deploy`` is now strictly idempotent: ``_lock_for_db_deploy``
    no longer accepts DEPLOYING (which previously caused duplicate
    task delivery to forcefully remove + recreate the container).
    Duplicate delivery now no-ops cleanly.
"""

from __future__ import annotations

import logging
import traceback
import uuid

from celery import shared_task
from django.db import transaction
from django.db.utils import InterfaceError, OperationalError
from django.utils import timezone

from core.global_settings.config import SERVICE_STATUS_CHOICES  # type: ignore
from deploy.models import BuildCacheArtifact, BaseRuntimeImage, Deploy, DeploymentStatusChoices  # type: ignore
from deployments.core.db_deployer import (
    DB_PLATFORMS,
    DBDeployer,
    validate_db_config,
)
from deployments.common import parse_config, as_bool
from deployments.common.exceptions import (
    DeploymentError,
    DeploymentCancelled,
    DeploymentLockError,
    StaleDeploymentWorkerError,
    InvalidServiceStateError,
    DeploymentValidationError,
    ContainerTimeoutError,
    OrchestratorDeploymentError,
    to_deployment_error,
)
from deployments.common.retry import is_retryable_exception
from deployments.core.state.locks import acquire_service_deployment_lock
from deployments.core.state.manager import StateManager
from services.models import Service  # type: ignore
from services.revisioning import ensure_revision_for_deploy, activate_revision_locked, mark_revision_failed, get_active_deploy

from .services.deploy_service import DeployService
from .services.stop_service import StopService
from .db_deploy_config import (
    _DB_DEFAULT_DATA_PATHS,
    _build_db_cfg,
    _collect_service_volumes,
    _ensure_default_db_volume,
    _resolve_platform,
)
from .schedules import monitor_services  # noqa: F401  — re-export for beat
from .task_handlers.database import (
    _create_deploy_log,
    _lock_for_db_deploy,
    _mark_failure,
    _mark_success,
    _run_db_deploy_locked,
)


logger = logging.getLogger(__name__)


@shared_task(name="deployments.celery.tasks.refresh_volume_usage_snapshots")
def refresh_volume_usage_snapshots():
    """Refresh storage snapshots in one Docker system-df request."""
    from deployments.core.volume_storage import refresh_volume_usage_snapshots as refresh
    return refresh()

@shared_task(name="deployments.celery.tasks.reconcile_service_billing")
def reconcile_service_billing():
    """Reconcile Swarm runtime usage and debit service-owner credit."""
    from services.billing import BillingRuntimeUnavailable, reconcile_service_billing as reconcile

    try:
        return reconcile()
    except BillingRuntimeUnavailable as exc:
        # Docker failures are unknown state, not evidence that workloads stopped.
        # The next beat tick retries from the unchanged session cursors.
        logger.warning(
            "Service billing skipped because Swarm state is unavailable: %s",
            exc,
        )
        return {"status": "runtime_unavailable", "error": str(exc)[:300]}



@shared_task(
    bind=True,
    max_retries=5,
    default_retry_delay=10,
    name="deployments.celery.tasks.force_cancel_deploy_cleanup",
)
def force_cancel_deploy_cleanup(self, service_id: str, deploy_id: int, lifecycle_generation: int) -> None:
    """Clean a cancelled first-deploy runtime after acquiring its service lock."""
    from deployments.core.state.locks import acquire_service_deployment_lock
    from services.api.runtime import _force_cancel_runtime_cleanup

    try:
        with acquire_service_deployment_lock(service_id) as deployment_lock:
            service = Service.objects.filter(pk=service_id).first()
            deploy = Deploy.objects.filter(pk=deploy_id, service_id=service_id).first()
            if service is None or deploy is None:
                return
            expected_revision = str(service.active_revision_id or "")
            expected_desired_state = "running" if expected_revision else "stopped"
            if (
                int(service.lifecycle_generation or 0) != int(lifecycle_generation)
                or str(service.desired_state or "").lower()
                != expected_desired_state
            ):
                logger.info(
                    "Skipping force-cancel cleanup for service=%s deploy=%s because its lifecycle intent changed.",
                    service_id, deploy_id,
                )
                return

            def owns_cleanup() -> bool:
                if not deployment_lock.assert_held():
                    return False
                filters = {
                    "pk": service_id,
                    "lifecycle_generation": int(lifecycle_generation),
                    "desired_state": expected_desired_state,
                }
                if expected_revision:
                    filters["active_revision_id"] = expected_revision
                else:
                    filters["active_revision__isnull"] = True
                return Service.objects.filter(**filters).exists()

            if service.active_revision_id:
                report = {
                    "preserved_for_active_revision": str(service.active_revision_id),
                    "errors": [],
                }
            else:
                report = _force_cancel_runtime_cleanup(
                    service,
                    container_name=service.get_docker_service_name(),
                    deploy=deploy,
                    ownership_check=owns_cleanup,
                )
            if not owns_cleanup():
                logger.info(
                    "Skipping stale force-cancel projection for service=%s deploy=%s.",
                    service_id,
                    deploy_id,
                )
                return
            cleanup_status = "critical" if report["errors"] else (
                "pending" if service.active_revision_id else "clean"
            )
            with transaction.atomic():
                locked_service = Service.objects.select_for_update().filter(pk=service_id).first()
                locked_deploy = Deploy.objects.select_for_update().filter(
                    pk=deploy_id,
                    service_id=service_id,
                    status=DeploymentStatusChoices.CANCELLED,
                ).first()
                if (
                    locked_service is None
                    or locked_deploy is None
                    or int(locked_service.lifecycle_generation or 0) != int(lifecycle_generation)
                    or str(locked_service.desired_state or "").lower() != expected_desired_state
                    or str(locked_service.active_revision_id or "") != expected_revision
                ):
                    return
                Deploy.objects.filter(pk=locked_deploy.pk).update(
                    cleanup_status=cleanup_status,
                    cleanup_failures=list(report["errors"]),
                    reconciliation_required=bool(report["errors"] or locked_service.active_revision_id),
                    updated_at=timezone.now(),
                )
                if report["errors"]:
                    StateManager.transition_service(
                        locked_service.pk,
                        SERVICE_STATUS_CHOICES.FAILED,
                        update_fields={"desired_state": "stopped", "task_id": None, "deploy_started": None},
                        expected_lifecycle_generation=lifecycle_generation,
                    )
                elif not locked_service.active_revision_id:
                    StateManager.transition_service(
                        locked_service.pk,
                        SERVICE_STATUS_CHOICES.STOPPED,
                        update_fields={"desired_state": "stopped", "task_id": None, "deploy_started": None},
                        expected_lifecycle_generation=lifecycle_generation,
                    )
            try:
                from deploy.base_images import base_image_settings, release_base_image_leases
                release_base_image_leases(
                    str(deploy.pk),
                    remove_if_unretained=not base_image_settings()["retain_after_deploy"],
                )
            except Exception:
                logger.exception("Could not release base image leases for cancelled deploy=%s", deploy.pk)
    except StaleDeploymentWorkerError:
        logger.info(
            "Force-cancel cleanup lost lifecycle ownership for service=%s deploy=%s.",
            service_id,
            deploy_id,
        )
        return
    except DeploymentLockError as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=self.default_retry_delay)
        logger.exception("Force-cancel cleanup exhausted lock retries for deploy=%s", deploy_id)
        Deploy.objects.filter(pk=deploy_id, status=DeploymentStatusChoices.CANCELLED).update(
            cleanup_status="critical",
            reconciliation_required=True,
            cleanup_failures=[{"error": "Deployment lock remained held beyond cleanup retry limit."}],
            updated_at=timezone.now(),
        )


def _finalize_owned_deployment_failure(deploy_id, task_id: str, error: DeploymentError) -> bool:
    """Commit a final failure only while this task still owns the Service."""
    diagnostic_keys = (
        "registry_error",
        "registry_error_code",
        "registry_error_retryable",
        "registry_error_retry_reason",
        "build_error_message",
        "docker_build_error",
        "docker_build_output_tail",
        "base_image_refs",
        "base_image_registries",
        "cache_sources",
        "build_arg_names",
        "build_scope",
        "build_request_tag",
        "docker_explanation",
        "docker_response",
        "docker_runtime",
        "docker_api_reached",
        "reason_code",
        "http_status",
    )
    diagnostics = {
        key: error.details[key]
        for key in diagnostic_keys
        if key in (error.details or {})
    }
    with transaction.atomic():
        deploy_item = (
            Deploy.objects.select_for_update()
            .filter(pk=deploy_id)
            .first()
        )
        if deploy_item is None:
            return False
        service = (
            Service.objects.select_for_update()
            .filter(pk=deploy_item.service_id)
            .first()
        )
        if service is None or str(service.task_id or "") != str(task_id):
            return False

        if (
            str(deploy_item.execution_task_id or "") == str(task_id)
            and deploy_item.status in (
                DeploymentStatusChoices.PENDING,
                DeploymentStatusChoices.RUNNING,
            )
        ):
            StateManager.transition_deploy_terminal_if_owned(
                deploy_item.pk,
                DeploymentStatusChoices.FAILED,
                task_id=str(task_id),
                update_fields={
                    "stage": str(getattr(error, "stage", None) or "deployment_failed")[:64],
                    "status_message": str(error.user_message or "Deployment failed.")[:500],
                    "error_message": str(error.user_message or "Deployment failed.")[:1000],
                    "progress": 100,
                },
                event_payload={
                    "event_id": str(uuid.uuid4()),
                    "trace_id": str(deploy_item.pk),
                    "deployment_id": str(deploy_item.pk),
                    "service_id": str(deploy_item.service_id),
                    "revision_id": str(deploy_item.revision_id or ""),
                    "task_id": str(task_id),
                    "event_type": "deployment.final_failure.error",
                    "stage": str(getattr(error, "stage", None) or "deployment_failed")[:64],
                    "level": "error",
                    "message": str(error.user_message or "Deployment failed.")[:500],
                    "progress": 100,
                    "details": {
                        "error_code": str(getattr(error, "code", "DEPLOYMENT_FAILED")),
                        "error_category": str(getattr(error, "category", "deployment_error")),
                        "recoverable": bool(getattr(error, "recoverable", False)),
                        "technical_message": str(
                            getattr(error, "technical_message", None) or error
                        )[:4000],
                        "controlled_by": "celery_retry_policy",
                        **diagnostics,
                    },
                },
            )
            deploy_item.refresh_from_db(fields=["status"])

        if deploy_item.status == DeploymentStatusChoices.FAILED and deploy_item.revision_id:
            # Recoverable failures leave the immutable revision reusable while
            # Celery retries. Mark it failed only at this owner-checked final
            # terminalization boundary after the retry budget is exhausted.
            try:
                from services.revisioning import mark_revision_failed

                mark_revision_failed(deploy_item.revision_id)
            except Exception:
                logger.exception(
                    "Failed to mark exhausted deployment revision %s as failed.",
                    deploy_item.revision_id,
                )

        if (
            deploy_item.status == DeploymentStatusChoices.FAILED
            and service.status in (
                SERVICE_STATUS_CHOICES.QUEUED,
                SERVICE_STATUS_CHOICES.DEPLOYING,
            )
            and str(service.task_id or "") == str(task_id)
        ):
            StateManager.transition_service(
                service.pk,
                SERVICE_STATUS_CHOICES.FAILED,
                update_fields={"deploy_started": None, "task_id": None},
            )
            return True
        return False


# ===========================================================================
# App deploy / stop
# ===========================================================================

@shared_task(name="deployments.celery.tasks.expire_idle_shell_sessions")
def expire_idle_shell_sessions_task() -> dict:
    """Expire restricted shell sessions that have exceeded the operator idle timeout."""
    from services.shell import expire_idle_sessions
    count = expire_idle_sessions()
    logger.info("Expired %s idle restricted shell sessions", count)
    return {"status": "ok", "expired": count}


@shared_task(bind=True, max_retries=3, default_retry_delay=15)
def deploy(self, deploy_id, force_rebuild=False) -> None:
    logger.info("Initializing background processing for deploy_id: %s", deploy_id)

    # Guard: never run the app/zip pipeline for DB platforms
    try:
        deploy_item = (
            Deploy.objects
            .select_related("service", "service__plan")
            .filter(pk=deploy_id)
            .first()
        )
    except (OperationalError, InterfaceError) as exc:
        error = DeploymentError(
            "Deployment could not be loaded because the database is temporarily unavailable.",
            stage="deployment_routing",
            recoverable=True,
            code="DEPLOYMENT_PREFETCH_DATABASE_UNAVAILABLE",
            category="transient_database_error",
            technical_message=f"Database prefetch failed ({type(exc).__name__}).",
            user_message="Deployment processing will be retried because the database is temporarily unavailable.",
            details={"exception_type": type(exc).__name__},
        )
        try:
            retry_owner = Deploy.objects.filter(
                pk=deploy_id,
                execution_task_id=str(self.request.id),
                service__task_id=str(self.request.id),
                status__in=(DeploymentStatusChoices.PENDING, DeploymentStatusChoices.RUNNING),
                cancel_requested=False,
            ).exists()
        except (OperationalError, InterfaceError) as ownership_exc:
            # Ownership is unknown, so do not terminalize. Requeue this same
            # task id within its existing budget; execution rechecks ownership
            # under the normal database lock before any deployment mutation.
            if self.request.retries < self.max_retries:
                raise self.retry(exc=error)
            raise error from ownership_exc
        if retry_owner and self.request.retries < self.max_retries:
            raise self.retry(exc=error)
        if retry_owner:
            _finalize_owned_deployment_failure(deploy_id, str(self.request.id), error)
        raise error from exc
    except Exception as exc:
        translated = to_deployment_error(exc, stage="deployment_routing")
        logger.exception("Unexpected database-platform guard failure for deploy_id=%s", deploy_id)
        raise translated from exc
    try:
        if deploy_item is not None:
            cfg = parse_config(deploy_item.config)
            # The Service Plan is the authoritative runtime family.
            # Deploy.config is only a compatibility fallback for older rows.
            platform = (
                getattr(getattr(deploy_item.service, "plan", None), "platform", "")
                or cfg.get("platform")
                or ""
            )
            platform = str(platform).lower().strip()
            if platform in DB_PLATFORMS:
                logger.warning(
                    "deploy task received DB platform '%s' for deploy_id=%s; "
                    "redirecting to run_db_deploy",
                    platform, deploy_id,
                )
                # Preserve the task owner. _lock_for_db_deploy fences
                # duplicate deliveries against Deploy.execution_task_id and
                # Service.task_id; .delay() would create a new task id and make
                # this valid mis-routed DB deployment a no-op.
                run_db_deploy.apply(
                    args=[str(deploy_id)],
                    task_id=str(self.request.id),
                )
                return
    except Exception as exc:
        # Runtime-family detection is a routing safety boundary. Never fall
        # through to the application build path after that boundary failed:
        # a database deployment could otherwise be treated as a normal app.
        translated = to_deployment_error(exc, stage="deployment_routing")
        logger.exception(
            "DB platform guard failed for deploy_id=%s; refusing app-path fallback: %s",
            deploy_id,
            translated.technical_message,
        )
        raise translated from exc

    try:
        # A cancelled deployment must never be resurrected by Celery retry
        # handling after the API has already made the state terminal.
        if Deploy.objects.filter(pk=deploy_id, cancel_requested=True).exists():
            logger.info("Deploy %s is already cancelled; skipping worker execution.", deploy_id)
            return
        DeployService().execute(
            deploy_id,
            task_id=str(self.request.id),
            allow_owned_retry=bool(self.request.retries),
            force_rebuild=bool(force_rebuild),
        )
    except InvalidServiceStateError:
        logger.info(
            "Skipping deploy execution because lifecycle ownership/state changed for deploy_id=%s.",
            deploy_id,
        )
        raise
    except DeploymentError as exc:
        # DeploymentError with recoverable=True MAY be retried.  Others
        # are permanent.  Legacy code retried on ANY DeploymentError,
        # wasting resources on bad Dockerfiles.
        try:
            retry_owner = Deploy.objects.filter(
                pk=deploy_id,
                execution_task_id=str(self.request.id),
                service__task_id=str(self.request.id),
                status__in=(
                    DeploymentStatusChoices.PENDING,
                    DeploymentStatusChoices.RUNNING,
                ),
                cancel_requested=False,
            ).exists()
        except (OperationalError, InterfaceError) as ownership_exc:
            if getattr(exc, "recoverable", False) and self.request.retries < self.max_retries:
                raise self.retry(exc=exc)
            # Without a successful owner check, never write terminal state.
            raise exc from ownership_exc
        if (
            getattr(exc, "recoverable", False)
            and retry_owner
            and self.request.retries < self.max_retries
        ):
            logger.warning(
                "Recoverable deployment error for deploy_id=%s (attempt %d/%d): %s",
                deploy_id, self.request.retries + 1, self.max_retries + 1, exc,
            )
            raise self.retry(exc=exc)
        if not retry_owner and getattr(exc, "recoverable", False):
            logger.info(
                "Not retrying deployment %s because its attempt is terminal or no longer owned by task=%s.",
                deploy_id,
                self.request.id,
            )
        elif retry_owner:
            _finalize_owned_deployment_failure(
                deploy_id,
                str(self.request.id),
                exc,
            )
        logger.exception("Deployment failed after retry policy evaluation for deploy_id: %s", deploy_id)
        raise
    except Exception as exc:
        # Unknown Python exceptions are platform bugs by default, not
        # transient deployment failures.  Translate them at the worker
        # boundary so NameError/AttributeError/KeyError/internal invariant
        # failures do not cause repeated deploy attempts.  Explicitly
        # recoverable DeploymentError subclasses are handled above.
        if Deploy.objects.filter(pk=deploy_id, cancel_requested=True).exists():
            logger.info("Deploy %s was cancelled while failing; suppressing retry.", deploy_id)
            return
        translated = to_deployment_error(exc, stage="deployment")
        _finalize_owned_deployment_failure(
            deploy_id,
            str(self.request.id),
            translated,
        )
        logger.exception(
            "Non-recoverable deployment exception for deploy_id=%s: code=%s technical=%s",
            deploy_id, translated.code, translated.technical_message,
        )
        raise translated from exc


@shared_task(bind=True, max_retries=3, default_retry_delay=10)
def stop(self, service_id, expected_lifecycle_generation=None) -> None:
    logger.info(
        "Initializing stop for service_id: %s expected_lifecycle_generation=%s",
        service_id,
        expected_lifecycle_generation,
    )
    try:
        StopService().execute(
            service_id,
            expected_lifecycle_generation=expected_lifecycle_generation,
        )
    except InvalidServiceStateError:
        pass
    except Exception as exc:
        if self.request.retries < self.max_retries:
            logger.warning(
                "Stop error; re-enqueueing (ID: %s, attempt %d/%d)",
                service_id, self.request.retries + 1, self.max_retries + 1,
            )
            raise self.retry(exc=exc)
        logger.exception("Stop exhausted retries for service_id: %s", service_id)
        raise


@shared_task(bind=True, max_retries=3, default_retry_delay=10, name="deployments.celery.tasks.restart_service")
def restart_service(self, service_id, expected_lifecycle_generation=None) -> None:
    """Restart the current runtime without rebuilding or mutating its Deploy."""
    from deployments.core.state.locks import acquire_service_deployment_lock
    from deployments.core.manager.container_manager import Container
    from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver

    task_id = str(self.request.id or "")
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
        if self.request.retries < self.max_retries:
            logger.warning(
                "Restart failed for service=%s attempt=%s/%s: %s",
                service_id,
                self.request.retries + 1,
                self.max_retries + 1,
                exc,
            )
            raise self.retry(exc=exc)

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

@shared_task(bind=True, max_retries=3, default_retry_delay=15, name="deployments.celery.tasks.rollback_deployment")
def rollback_deployment(
    self,
    deployment_id: str | int,
    *,
    expected_lifecycle_generation: int,
    expected_previous_deploy_id: str,
) -> None:
    """Restore a previously promoted immutable Release through RuntimeContract."""
    from deployments.celery.services.rollback_service import ReleaseRollbackService

    task_id = str(self.request.id or "")
    try:
        ReleaseRollbackService().execute(
            deployment_id,
            task_id=task_id,
            expected_lifecycle_generation=int(expected_lifecycle_generation),
            expected_previous_deploy_id=str(expected_previous_deploy_id),
            allow_owned_retry=bool(self.request.retries),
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
            and self.request.retries < self.max_retries
        ):
            logger.warning(
                "Recoverable rollback failure attempt=%s retry=%s/%s: %s",
                deployment_id,
                self.request.retries + 1,
                self.max_retries + 1,
                exc,
            )
            raise self.retry(exc=exc)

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


from .task_handlers.base_images import (
    _mark_base_image_retry_pending,
    _mark_base_image_terminal_failure,
)


@shared_task(bind=True, max_retries=2, default_retry_delay=10)
def build_base_runtime_image(self, base_image_id, force_rebuild=False, build_policy=None) -> None:
    """Build/rebuild one registered operator base runtime image."""
    from .task_handlers.base_images import handle_build_base_runtime_image

    return handle_build_base_runtime_image(
        self,
        base_image_id,
        force_rebuild=force_rebuild,
        build_policy=build_policy,
        mark_retry_pending=_mark_base_image_retry_pending,
        mark_terminal_failure=_mark_base_image_terminal_failure,
        logger=logger,
    )

@shared_task(bind=True, max_retries=0, name="deployments.celery.tasks.dispatch_deployment_event_outbox")
def dispatch_deployment_event_outbox(self, batch_size=100) -> dict[str, int]:
    """Project durable deployment events without making projection authoritative."""
    from deploy.event_pipeline import finish_outbox_dispatch
    from deployments.common.event_outbox import dispatch_pending

    try:
        return dispatch_pending(batch_size=batch_size)
    finally:
        finish_outbox_dispatch()

@shared_task(bind=True, max_retries=0, name="deployments.celery.tasks.prune_deployment_event_outbox")
def prune_deployment_event_outbox(self, retention_days=None, batch_size=1000):
    """Prune only already-dispatched deployment events past retention."""
    from deployments.common.event_outbox import prune_dispatched

    if retention_days is None:
        import os
        retention_days = int(os.environ.get("DEPLOYMENT_EVENT_OUTBOX_RETENTION_DAYS", "30"))
    return {"deleted": prune_dispatched(older_than_days=retention_days, batch_size=batch_size)}

@shared_task(bind=True, max_retries=0, name="deployments.celery.tasks.maintain_build_cache")
def maintain_build_cache(self, force=False) -> dict[str, object]:
    """Reconcile tenant application-image retention and global BuildKit GC."""
    from deploy.build_cache import (
        build_cache_policy,
        enforce_service_cache_quota,
        enforce_user_cache_quota,
        prune_global_build_cache,
    )
    policy = build_cache_policy()
    if not policy["enabled"] and not force:
        return {"status": "disabled"}

    service_ids = (
        BuildCacheArtifact.objects.filter(reclaimed_at__isnull=True)
        .values_list("service_id", flat=True)
        .distinct()
    )
    user_ids = (
        BuildCacheArtifact.objects.filter(reclaimed_at__isnull=True)
        .values_list("user_id", flat=True)
        .distinct()
    )
    service_results = [
        enforce_service_cache_quota(str(service_id))
        for service_id in service_ids.iterator()
    ]
    user_results = [
        enforce_user_cache_quota(str(user_id))
        for user_id in user_ids.iterator()
    ]
    global_result = prune_global_build_cache(force=bool(force))
    return {
        "status": global_result.get("status", "ok"),
        "services": len(service_results),
        "users": len(user_results),
        "tenant_removed": sum(
            int(item.get("removed", 0))
            for item in service_results + user_results
        ),
        "tenant_reclaimed_bytes": sum(
            int(item.get("reclaimed_bytes", 0))
            for item in service_results + user_results
        ),
        "global": global_result,
    }


@shared_task(bind=True, max_retries=0, name="deployments.celery.tasks.reclaim_released_volumes")
def reclaim_released_volumes(self, batch_size=100) -> dict[str, int]:
    """Reclaim expired released volumes without hiding physical storage state."""
    from datetime import timedelta
    import docker.errors
    from services.models import Volume as RegistryVolume
    from deployments.core.manager.volume_manager import Volume as DockerVolume
    from core.settings_service import volume_release_retention_days

    retention_days = volume_release_retention_days()
    cutoff = timezone.now() - timedelta(days=retention_days)
    try:
        limit = max(1, min(int(batch_size), 1000))
    except (TypeError, ValueError):
        limit = 100

    candidates = list(
        RegistryVolume.objects.filter(
            service__isnull=True,
            released_at__isnull=False,
            released_at__lte=cutoff,
        ).order_by("released_at").values_list("pk", flat=True)[:limit]
    )

    reclaimed = failed = skipped = 0

    for volume_id in candidates:
        with transaction.atomic():
            row = (
                RegistryVolume.objects.select_for_update()
                .filter(
                    pk=volume_id,
                    service__isnull=True,
                    released_at__isnull=False,
                    released_at__lte=cutoff,
                )
                .first()
            )
            if row is None:
                skipped += 1
                continue

            row.reclaim_attempted_at = timezone.now()
            row.reclaim_error = ""
            row.save(update_fields=[
                "reclaim_attempted_at", "reclaim_error", "updated_at",
            ])
            docker_name = row.get_docker_volume_name()

            try:
                docker_volume = DockerVolume(
                    docker_name,
                    require_managed=True,
                    volume_id=str(row.pk),
                    user_id=str(row.user_id),
                    service_id=str(row.service_id or ""),
                    require_provenance=bool(row.released_at),
                )
                try:
                    raw_volume = docker_volume.client.volumes.get(docker_name)
                except docker.errors.NotFound:
                    raw_volume = None

                if raw_volume is not None:
                    docker_volume._validate_existing_identity(raw_volume)
                    docker_volume.remove()
                    try:
                        docker_volume.client.volumes.get(docker_name)
                    except docker.errors.NotFound:
                        pass
                    else:
                        raise RuntimeError(
                            f"Docker volume {docker_name!r} still exists after reclaim."
                        )

                # pre_delete safely observes an already-absent Docker volume.
                row.delete()
                reclaimed += 1
            except Exception as exc:
                failed += 1
                RegistryVolume.objects.filter(pk=row.pk).update(
                    reclaim_error=f"{type(exc).__name__}: {exc}",
                    updated_at=timezone.now(),
                )
                logger.exception(
                    "Released volume reclaim failed volume=%s docker=%s",
                    row.pk,
                    docker_name,
                )

    return {
        "retention_days": retention_days,
        "candidates": len(candidates),
        "reclaimed": reclaimed,
        "failed": failed,
        "skipped": skipped,
    }















@shared_task(
    bind=True,
    max_retries=2,
    default_retry_delay=20,
    name="deployments.celery.tasks.run_db_deploy",
)
def run_db_deploy(self, deploy_id: str | int, force_reinit: bool = False) -> None:
    """Hold the Service advisory lock across DB claim and Docker execution."""
    service_id = (
        Deploy.objects.filter(pk=deploy_id)
        .values_list("service_id", flat=True)
        .first()
    )
    if service_id is None:
        logger.error("run_db_deploy: Deploy %s does not exist", deploy_id)
        return
    try:
        with acquire_service_deployment_lock(service_id):
            return _run_db_deploy_locked(self, deploy_id, force_reinit)
    except DeploymentLockError as exc:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc, countdown=self.default_retry_delay)
        logger.info(
            "run_db_deploy could not acquire service lock after retries; leaving deploy=%s for monitor recovery.",
            deploy_id,
        )



