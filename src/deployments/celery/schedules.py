
from datetime import timedelta
import os
import logging
import threading
import time
import uuid
from functools import wraps

from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from core.utils import make_uuid4

from core.global_settings.config import SERVICE_STATUS_CHOICES
from deployments.core.swarm import SwarmRuntime
from deployments.core.state.manager import StateManager
from deployments.core.state.locks import acquire_service_deployment_lock
from deployments.common.exceptions import DeploymentLockError
from deploy.models import (
    Deploy,
    DeploymentStatusChoices,
)
from services.models import Service
from services.lifecycle.authority import get_authoritative_deploy
from services.revisioning import ensure_revision_for_deploy

from .monitoring.policies import ACTIVE_DEPLOY_STATUSES, ACTIVE_SERVICE_STATUSES, runtime_policies
from .monitoring.actions import (
    mark_service_failed,
    mark_deploy_failed,
    mark_deploy_timeout,
    mark_rollback_complete,
    mark_rollback_failed,
)

from .monitoring.lease import _monitor_lease_loss, _monitor_lease_lost
from .monitoring.reconciliation import (
    _service_platform,
    _is_database_service,
    _queue_desired_state_deployment,
    _reconcile_desired_state,
    _reconcile_service_runtime,
    _native_reconciliation_plan,
    _service_has_active_native_deployment,
    _reconcile_service_runtime_swarm,
    _reconcile_base_runtime_builds,
)

logger = logging.getLogger(__name__)


# Stages where a container is not expected yet OR is still initialising
# (MySQL/MariaDB official entrypoint can take 30-120 s after the container
# is "running").  Monitor must NOT fail the deploy for a missing /
# non-running container during these stages.
# Stages where a container is not expected to exist yet (build / prepare).
# health_check / credentials / container_startup are excluded: by then a
# container should exist and a missing one is a real failure.
# Docker Swarm can transiently report zero running replicas while an
# on-failure restart is between task attempts. Treat those states as degraded,
# not terminal, until no desired-running task remains in a non-terminal state.
def _swarm_failure_details(runtime, service_name: str, state) -> dict:
    details = {
        "runtime": "docker-swarm",
        "service": service_name,
        "replicas_desired": getattr(state, "replicas_desired", 0) if state else 0,
        "replicas_running": getattr(state, "replicas_running", 0) if state else 0,
        "update_state": getattr(state, "update_state", None) if state else None,
        "update_message": getattr(state, "update_message", None) if state else None,
        "tasks": [
            {
                "task_id": task.task_id,
                "desired_state": task.desired_state,
                "state": task.state,
                "node_id": task.node_id,
                "node_name": task.node_name,
                "error": task.error,
                "message": task.message,
                "image": task.image,
            }
            for task in (getattr(state, "tasks", ()) or ())
        ],
    }
    try:
        raw = runtime.service_logs(service_name, tail=100)
        details["service_logs"] = (
            raw.decode("utf-8", "replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw or "")
        )[-12000:]
    except Exception as exc:
        details["service_logs"] = f"<log collection failed: {exc}>"
    return details

PRE_CONTAINER_STAGES = frozenset({
    "",
    "idle",
    "starting",
    "validation",
    "prepare_resources",
    "platform_detection",
    "entrypoint_detection",
    "image_build",
    "dockerfile",
    "state_snapshot",
    "cancelled",
    "cancel_requested",
    "timeout_requested",
    "image_pull",
    "volume_creation",
    "network_creation",
    "container_replacement",
    "container_creation",
})



@shared_task(name="deployments.celery.schedules.sync_swarm_infrastructure")
def sync_swarm_infrastructure():
    try:
        from deployments.core.swarm import sync_swarm_nodes
        return sync_swarm_nodes()
    except Exception as exc:
        logger.exception("Swarm infrastructure synchronization failed: %s", exc)
        return {"status": "error", "error": str(exc)}


def create_deploy_log(
    deploy,
    stage,
    message,
    *,
    level="info",
    event_type="deployment.monitor",
    progress=None,
    details=None,
    exception_type="",
    traceback="",
):
    """Persist a scheduler event through the durable deployment outbox."""
    try:
        from deployments.core.sink import DBAndChannelEventSink
        from deployments.core.types import DeploymentEvent

        event_details = {
            **(details or {}),
            "event_type": event_type,
        }
        if exception_type:
            event_details["exception_type"] = exception_type
        if traceback:
            event_details["traceback"] = traceback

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
            "Failed to persist durable scheduler event for deploy %s stage=%s",
            getattr(deploy, "pk", "?"),
            stage,
        )


def _distributed_scheduler_gate(task):
    """Run a monitor tick under a renewable, owner-released Redis lease."""
    @wraps(task)
    def wrapped(self, *args, **kwargs):
        policies = runtime_policies()
        if not policies["monitor_enabled"]:
            logger.info("Monitor disabled by operator settings")
            return {"status": "disabled"}

        try:
            import redis

            raw = os.getenv("CELERY_BROKER_URL") or os.getenv("REDIS_URL") or "redis://redis:6379/0"
            client = redis.Redis.from_url(raw, decode_responses=True)
            lock_key = "deployer:monitor:lock"
            run_key = "deployer:monitor:last_run"
            lock_seconds = max(5, int(policies["scheduler_lock_seconds"]))
            interval = int(policies["monitor_interval_seconds"])
            now = int(time.time())
            token = f"{self.request.id}:{uuid.uuid4()}"
            if not client.set(lock_key, token, nx=True, ex=lock_seconds):
                return {"status": "locked"}
        except Exception as exc:
            logger.warning("Monitor scheduler gate unavailable; skipping mutation tick: %s", exc)
            return {"status": "scheduler_unavailable", "error": str(exc)[:500]}

        stopped = threading.Event()
        lease_lost = threading.Event()

        def renew_lease():
            script = (
                "if redis.call('get', KEYS[1]) == ARGV[1] then "
                "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
            )
            while not stopped.wait(max(1, lock_seconds // 3)):
                try:
                    if not client.eval(script, 1, lock_key, token, lock_seconds):
                        lease_lost.set()
                        logger.error("Monitor scheduler lease ownership was lost")
                        return
                except Exception:
                    lease_lost.set()
                    logger.exception("Unable to renew monitor scheduler lease")
                    return

        renewer = threading.Thread(target=renew_lease, name="monitor-scheduler-lease", daemon=True)
        renewer.start()
        try:
            try:
                last = int(client.get(run_key) or 0)
            except Exception as exc:
                logger.warning("Monitor scheduler gate unavailable; skipping mutation tick: %s", exc)
                return {"status": "scheduler_unavailable", "error": str(exc)[:500]}
            now = int(time.time())
            if now - last < interval:
                return {"status": "throttled", "next_in": interval - (now - last)}
            lease_context = _monitor_lease_loss.set(lease_lost)
            try:
                result = task(self, *args, **kwargs)
            finally:
                _monitor_lease_loss.reset(lease_context)
            if lease_lost.is_set():
                return {"status": "lease_lost"}
            if isinstance(result, dict) and result.get("status") == "ok":
                # Cadence is written only while this exact owner still holds
                # the lease, in the same Redis operation that validates it.
                wrote = client.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "redis.call('set', KEYS[2], ARGV[2], 'EX', ARGV[3]); return 1 "
                    "else return 0 end",
                    2,
                    lock_key,
                    run_key,
                    token,
                    int(time.time()),
                    max(lock_seconds * 3, interval * 3),
                )
                if not wrote:
                    lease_lost.set()
                    return {"status": "lease_lost"}
            return result
        finally:
            stopped.set()
            renewer.join(timeout=max(1, lock_seconds // 3) + 1)
            try:
                client.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0",
                    1,
                    lock_key,
                    token,
                )
            except Exception:
                logger.warning("Unable to release monitor scheduler lock")

    return wrapped


@shared_task(bind=True, name="deployments.celery.schedules.monitor_services")
@_distributed_scheduler_gate
def monitor_services(self):
    """
    Dual-scan monitor reconciling three truths:
      1) Deploy.status (DB)
      2) Service.status (DB)
      3) Docker container reality

    Two independent scans:
      A. Active deployments (pending, running, rolling_back)
      B. Services needing runtime reconciliation (queued, deploying, running,
         stopping, succeeded)
    """
    policies = runtime_policies()

    # Finalize cancellations that never reached a worker. This is especially
    # important for timeout requests raised while a deployment is still pending.
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    _finalize_pending_cancellations()

    # ------------------------------------------------------------------
    # 1. Active deployments (pipeline progress / timeout)
    # ------------------------------------------------------------------
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    deployments = (
        Deploy.objects
        .select_related("service")
        .filter(status__in=ACTIVE_DEPLOY_STATUSES)
    )
    for deploy in deployments:
        if _monitor_lease_lost():
            return {"status": "lease_lost"}
        try:
            _reconcile_active_deploy(deploy)
        except Exception:
            logger.exception("Monitor error for deployment %s", deploy.pk)

    # ------------------------------------------------------------------
    # 2. Services that need runtime reconciliation
    # ------------------------------------------------------------------
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    _retry_orphaned_queued_deploys()
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    _recover_stale_pending_deploys(policies)
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    _recover_stale_running_deploys(policies)
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    _reconcile_base_runtime_builds(policies)
    if _monitor_lease_lost():
        return {"status": "lease_lost"}
    services = (
        Service.objects
        .select_related("active_revision")
        .filter(status__in=ACTIVE_SERVICE_STATUSES)[: int(policies["monitor_batch_size"])]
    )
    for service in services:
        if _monitor_lease_lost():
            return {"status": "lease_lost"}
        try:
            if _reconcile_desired_state(service):
                continue
            _reconcile_service_runtime(service)
        except Exception:
            logger.exception("Monitor error for service %s", service.pk)

    logger.info(
        "Monitor tick completed (deployments=%s, services=%s)",
        len(deployments),
        len(services),
        extra={"event": "monitor_tick", "deployments": len(deployments), "services": len(services)},
    )
    return {"status": "ok", "deployments": len(deployments), "services": len(services)}



def _finalize_pending_cancellations() -> None:
    """Terminalize pending deployments cancelled before their worker started."""
    candidates = (
        Deploy.objects
        .select_related("service")
        .filter(
            status=DeploymentStatusChoices.PENDING,
            cancel_requested=True,
        )
        .order_by("updated_at")[: int(runtime_policies()["monitor_batch_size"])]
    )
    for deploy in candidates:
        if _monitor_lease_lost():
            return
        try:
            StateManager.finalize_pending_cancellation(
                deploy.pk,
                message=deploy.error_message or "Deployment was cancelled before execution.",
            )
            service = deploy.service
            if service and service.status == SERVICE_STATUS_CHOICES.QUEUED:
                StateManager.transition_service(
                    service.pk,
                    SERVICE_STATUS_CHOICES.STOPPED,
                    update_fields={"desired_state": "stopped"},
                )
            logger.info("Finalized pre-start cancellation for deployment %s", deploy.pk)
        except Exception:
            logger.exception("Failed to finalize pending cancellation for deployment %s", deploy.pk)

def _retry_orphaned_queued_deploys() -> None:
    """Re-enqueue deployments whose DB transaction committed but Celery did not.

    This makes Redis/Celery outages non-fatal to the API request: the operation
    stays QUEUED/PENDING and is picked up automatically once the broker returns.
    """
    from deployments.celery.tasks import (
        deploy as app_deploy,
        run_db_deploy,
        rollback_deployment,
    )
    from deployments.core.db_deployer import DB_PLATFORMS
    from deployments.common import parse_config

    policies = runtime_policies()
    if not policies["recovery_enabled"]:
        return
    cutoff = timezone.now() - timedelta(seconds=int(policies["stale_worker_seconds"]))
    candidates = (
        Deploy.objects
        .select_related("service", "service__plan")
        .filter(
            status=DeploymentStatusChoices.PENDING,
            cancel_requested=False,
            updated_at__lt=cutoff,
        )
        .order_by("created_at")[: int(runtime_policies()["monitor_batch_size"])]
    )
    for deploy in candidates:
        if _monitor_lease_lost():
            return
        service = deploy.service
        if service is None or service.status != SERVICE_STATUS_CHOICES.QUEUED:
            continue
        lock_id = make_uuid4()
        try:
            # Bound automatic recovery per deployment so a permanently broken
            # broker/task does not create an infinite requeue loop.
            import redis as _redis
            raw = os.getenv("CELERY_BROKER_URL") or os.getenv("REDIS_URL") or "redis://redis:6379/0"
            rr = _redis.Redis.from_url(raw, decode_responses=True)
            recovery_key = f"deployer:recovery:deployment:{deploy.pk}"
            attempts = int(rr.get(recovery_key) or 0)
            if attempts >= int(policies["max_recovery_attempts"]):
                logger.error("Recovery limit reached for deployment %s", deploy.pk)
                continue

            is_rollback = str(getattr(deploy, "operation", "") or "").lower() == "rollback"
            task_kwargs = {}
            if is_rollback:
                expected_generation = int(getattr(service, "lifecycle_generation", 0) or 0)
                recovery_metadata = dict(getattr(deploy, "recovery_metadata", None) or {})
                recorded_generation = recovery_metadata.get("expected_lifecycle_generation")
                if recorded_generation is None or int(recorded_generation) != expected_generation:
                    logger.warning(
                        "Not re-queueing stale rollback deployment=%s recorded_generation=%s current_generation=%s",
                        deploy.pk,
                        recorded_generation,
                        expected_generation,
                    )
                    continue
                task = rollback_deployment
                task_kwargs = {
                    "expected_lifecycle_generation": expected_generation,
                    "expected_previous_deploy_id": str(deploy.previous_deploy_id or ""),
                }
            else:
                cfg = parse_config(deploy.config) if isinstance(deploy.config, dict) else {}
                platform = str(
                    cfg.get("platform")
                    or getattr(getattr(service, "plan", None), "platform", "")
                    or ""
                ).strip().lower()
                task = run_db_deploy if platform in DB_PLATFORMS else app_deploy

            # Commit the new owner before publishing the broker message. A fast
            # worker can therefore never race ahead of the ownership projection.
            with transaction.atomic():
                locked = (
                    Deploy.objects.select_for_update()
                    .select_related("service")
                    .filter(pk=deploy.pk)
                    .first()
                )
                if (
                    locked is None
                    or locked.status != DeploymentStatusChoices.PENDING
                    or locked.cancel_requested
                ):
                    continue
                locked_service = Service.objects.select_for_update().filter(
                    pk=locked.service_id
                ).first()
                if (
                    locked_service is None
                    or locked_service.status != SERVICE_STATUS_CHOICES.QUEUED
                ):
                    continue
                if is_rollback and (
                    int(locked_service.lifecycle_generation or 0)
                    != int(task_kwargs["expected_lifecycle_generation"])
                ):
                    continue
                locked.execution_task_id = str(lock_id)
                locked.worker_heartbeat_at = None
                locked.status_message = "Deployment re-queued after temporary broker unavailability."
                locked.updated_at = timezone.now()
                locked.save(update_fields=[
                    "execution_task_id",
                    "worker_heartbeat_at",
                    "status_message",
                    "updated_at",
                ])
                locked_service.task_id = str(lock_id)
                locked_service.save(update_fields=["task_id", "updated_at"])

            rr.incr(recovery_key)
            rr.expire(recovery_key, max(3600, int(policies["stale_worker_seconds"]) * 10))
            task.apply_async(
                args=[str(deploy.id)],
                kwargs=task_kwargs,
                task_id=lock_id,
                retry=True,
                retry_policy={
                    "max_retries": 5,
                    "interval_start": 0,
                    "interval_step": 0.5,
                    "interval_max": 3,
                },
            )
            logger.info(
                "Re-queued orphaned %s deployment %s with task_id=%s",
                "rollback" if is_rollback else "normal",
                deploy.pk,
                lock_id,
            )
        except Exception:
            logger.warning(
                "Unable to re-queue deployment %s; broker may still be unavailable.",
                deploy.pk, exc_info=True,
            )



def _deploy_worker_is_stale(deploy: Deploy, cutoff) -> bool:
    """Use heartbeat first, then start/update timestamps for pre-heartbeat workers."""
    activity_at = (
        getattr(deploy, "worker_heartbeat_at", None)
        or getattr(deploy, "started_at", None)
        or getattr(deploy, "updated_at", None)
    )
    return activity_at is None or activity_at < cutoff


def _recover_stale_pending_deploys(policies) -> None:
    """Fail and clean pending attempts that left their Service in DEPLOYING.

    A queued PENDING deployment is normally re-enqueued by
    _retry_orphaned_queued_deploys(). A PENDING row paired with a DEPLOYING
    Service means the worker crossed only part of the claim boundary. Once
    its update timestamp is stale, the Swarm recovery helper fences the
    service advisory lock before touching state or owned resources.
    """
    if not policies.get("recovery_enabled", True):
        return

    stale_after = int(policies.get("stale_worker_seconds", 120))
    cutoff = timezone.now() - timedelta(seconds=max(stale_after * 2, 60))
    candidates = (
        Deploy.objects.select_related("service", "revision")
        .filter(
            status=DeploymentStatusChoices.PENDING,
            service__status=SERVICE_STATUS_CHOICES.DEPLOYING,
            updated_at__lt=cutoff,
        )
        .order_by("updated_at")[: int(policies.get("monitor_batch_size", 50))]
    )
    runtime = SwarmRuntime()
    for deploy in candidates:
        if _monitor_lease_lost():
            return
        try:
            _recover_stale_swarm_worker_without_ready_runtime(
                deploy,
                runtime,
                reason=(
                    "Deployment remained pending while its Service was deploying, "
                    "and the owning worker no longer holds the service execution lock."
                ),
            )
        except Exception:
            logger.exception(
                "Stale pending deployment recovery failed for deploy=%s",
                deploy.pk,
            )


def _finalize_superseded_stale_deploy(locked, reason: str) -> None:
    """Terminalize an obsolete Deploy without changing its Service projection."""
    owner_task = str(locked.execution_task_id or "")
    StateManager.transition_deploy_system_terminal(
        locked.pk,
        DeploymentStatusChoices.CANCELLED,
        update_fields={
            "stage": "stale_worker_superseded",
            "progress": 100,
            "status_message": str(reason)[:500],
            "error_message": str(reason)[:1000],
        },
        expected_execution_task_id=owner_task,
        project_service=False,
        event_payload={
            "event_id": str(uuid.uuid4()),
            "trace_id": str(locked.pk),
            "deployment_id": str(locked.pk),
            "service_id": str(locked.service_id),
            "revision_id": str(locked.revision_id or ""),
            "task_id": "stale-recovery",
            "event_type": "deployment.stale_worker_superseded.warning",
            "stage": "stale_worker_superseded",
            "level": "warning",
            "message": str(reason)[:500],
            "progress": 100,
            "details": {"controlled_by": "stale_recovery", "service_projection_changed": False},
        },
    )


def _recover_stale_running_deploys(policies) -> None:
    """Recover stale deployment workers against authoritative Swarm task state."""
    return _recover_stale_running_deploys_swarm(policies)


def _recover_stale_swarm_worker_without_ready_runtime(deploy, runtime, *, reason: str) -> None:
    """Fence a lost worker and recover only journaled, label-owned Swarm resources."""
    try:
        with acquire_service_deployment_lock(deploy.service_id):
            with transaction.atomic():
                locked = (
                    Deploy.objects.select_for_update()
                    .select_related("service")
                    .filter(pk=deploy.pk)
                    .first()
                )
                if locked is None or locked.status not in {
                    DeploymentStatusChoices.PENDING,
                    DeploymentStatusChoices.RUNNING,
                }:
                    return
                stale_after = int(runtime_policies().get("stale_worker_seconds", 120))
                cutoff = timezone.now() - timedelta(seconds=max(stale_after * 2, 60))
                if not _deploy_worker_is_stale(locked, cutoff):
                    return
                service = Service.objects.select_for_update().filter(pk=locked.service_id).first()
                if service is None:
                    return

                recovery_metadata = dict(locked.recovery_metadata or {})
                expected_generation = (
                    recovery_metadata.get("expected_lifecycle_generation")
                    if str(locked.operation or "").lower() == "rollback"
                    else locked.expected_lifecycle_generation
                )
                generation_matches = (
                    expected_generation is None
                    or int(service.lifecycle_generation or 0) == int(expected_generation)
                )
                worker_task_id = str(locked.execution_task_id or "")
                service_task_id = str(service.task_id or "")
                cleanup_allowed = (
                    generation_matches
                    and service_task_id in ("", worker_task_id)
                )
                if not cleanup_allowed:
                    logger.info(
                        "Skipping stale runtime cleanup for deploy=%s; lifecycle generation or service task owner changed.",
                        locked.pk,
                    )
                cleanup_failures = []
                from deploy.models import DeploymentResource
                resources = (
                    list(
                        DeploymentResource.objects.select_for_update().filter(
                            deployment_id=locked.pk,
                            kind="runtime_service",
                            owned=True,
                        ).exclude(state="retired")
                    )
                    if cleanup_allowed
                    else []
                )
                journaled_names = {str(resource.name or "").strip() for resource in resources}
                for resource in resources:
                    name = str(resource.name or "").strip()
                    if not name:
                        continue
                    try:
                        try:
                            docker_service = runtime.client.services.get(name)
                        except DockerNotFound:
                            resource.state = "retired"
                            resource.retired_at = timezone.now()
                            resource.last_error = ""
                            resource.save(update_fields=["state", "retired_at", "last_error", "updated_at"])
                            continue
                        labels = ((docker_service.attrs or {}).get("Spec") or {}).get("Labels") or {}
                        if (
                            str(labels.get("passdeployer.deployment") or "")
                            != str(locked.pk)
                            or str(labels.get("passdeployer.service") or "")
                            != str(service.pk)
                        ):
                            error = "Runtime ownership labels do not match the lost deployment."
                            resource.state = "cleanup_pending"
                            resource.last_error = error
                            resource.save(update_fields=["state", "last_error", "updated_at"])
                            cleanup_failures.append({"resource": name, "error": error})
                            continue
                        if service.active_revision_id:
                            # The resource name may be shared with the active
                            # release. Swarm's update history is the safe rollback.
                            runtime.rollback_service(name)
                        else:
                            runtime.remove(name)
                        resource.state = "retired"
                        resource.retired_at = timezone.now()
                        resource.last_error = ""
                        resource.save(update_fields=["state", "retired_at", "last_error", "updated_at"])
                    except Exception as exc:
                        resource.state = "cleanup_pending"
                        resource.last_error = str(exc)[:2000]
                        resource.save(update_fields=["state", "last_error", "updated_at"])
                        cleanup_failures.append({"resource": name, "error": str(exc)[:1000]})

                # Recover Swarm services that were created/updated successfully
                # but whose DeploymentResource journal write was interrupted.
                # Only exact deployment + service ownership labels authorize mutation.
                try:
                    discovered = (
                        runtime.client.services.list(filters={
                            "label": [
                                f"passdeployer.deployment={locked.pk}",
                                f"passdeployer.service={service.pk}",
                            ]
                        })
                        if cleanup_allowed
                        else []
                    )
                except Exception:
                    discovered = []
                    logger.warning(
                        "Could not discover unjournaled Swarm resources for stale deploy=%s",
                        locked.pk,
                        exc_info=True,
                    )
                for docker_service in discovered:
                    attrs = docker_service.attrs or {}
                    spec = attrs.get("Spec") or {}
                    labels = spec.get("Labels") or {}
                    if (
                        str(labels.get("passdeployer.deployment") or "") != str(locked.pk)
                        or str(labels.get("passdeployer.service") or "") != str(service.pk)
                    ):
                        continue
                    name = str(spec.get("Name") or "").strip()
                    if not name or name in journaled_names:
                        continue
                    try:
                        if service.active_revision_id:
                            runtime.rollback_service(name)
                        else:
                            runtime.remove(name)
                        DeploymentResource.objects.update_or_create(
                            deployment_id=locked.pk,
                            kind="runtime_service",
                            name=name[:255],
                            defaults={
                                "runtime_id": str(getattr(docker_service, "id", "") or "")[:255],
                                "state": "retired",
                                "owned": True,
                                "metadata": {
                                    "service_id": str(service.pk),
                                    "deployment_id": str(locked.pk),
                                    "source": "stale_worker_label_discovery",
                                },
                                "last_error": "",
                                "retired_at": timezone.now(),
                            },
                        )
                    except Exception as exc:
                        try:
                            DeploymentResource.objects.update_or_create(
                                deployment_id=locked.pk,
                                kind="runtime_service",
                                name=name[:255],
                                defaults={
                                    "runtime_id": str(getattr(docker_service, "id", "") or "")[:255],
                                    "state": "cleanup_pending",
                                    "owned": True,
                                    "metadata": {
                                        "service_id": str(service.pk),
                                        "deployment_id": str(locked.pk),
                                        "source": "stale_worker_label_discovery",
                                    },
                                    "last_error": str(exc)[:2000],
                                },
                            )
                        except Exception:
                            logger.exception(
                                "Could not persist stale cleanup failure for unjournaled resource %s",
                                name,
                            )
                        cleanup_failures.append({"resource": name, "error": str(exc)[:1000]})

                cancelled = bool(locked.cancel_requested or not generation_matches)
                target = (
                    DeploymentStatusChoices.CANCELLED
                    if cancelled
                    else DeploymentStatusChoices.FAILED
                )
                event_type = "deployment.cancelled.warning" if cancelled else "deployment.worker_lost.error"
                message = (
                    "Deployment worker was lost and owned runtime recovery was completed."
                    if not cleanup_failures
                    else "Deployment worker was lost and runtime cleanup requires reconciliation."
                )
                committed = StateManager.transition_deploy_system_terminal(
                    locked.pk,
                    target,
                    update_fields={
                        "stage": "worker_lost_recovery",
                        "progress": 100,
                        "status_message": message,
                        "error_message": reason,
                        "cleanup_status": "critical" if cleanup_failures else "clean",
                        "cleanup_failures": cleanup_failures,
                        "reconciliation_required": bool(cleanup_failures or service.active_revision_id),
                    },
                    expected_execution_task_id=worker_task_id,
                    project_service=False,
                    event_payload={
                        "event_id": str(uuid.uuid4()),
                        "trace_id": str(locked.pk),
                        "deployment_id": str(locked.pk),
                        "service_id": str(locked.service_id),
                        "revision_id": str(locked.revision_id or ""),
                        "task_id": "stale-worker-recovery",
                        "event_type": event_type,
                        "stage": "worker_lost_recovery",
                        "level": "warning" if cancelled else "error",
                        "message": message,
                        "progress": 100,
                        "details": {
                            "reason": reason,
                            "cleanup_failures": cleanup_failures,
                            "expected_lifecycle_generation": expected_generation,
                            "actual_lifecycle_generation": int(service.lifecycle_generation or 0),
                        },
                    },
                )
                # A task-id mismatch with the same lifecycle generation can
                # still mean that another worker now owns this Service (for
                # example, a recovered/replaced task). Finalize this stale
                # Deploy row, but never project a Service status or clear the
                # newer worker's task_id from the stale recovery path.
                if not committed or not cleanup_allowed:
                    return

                desired_state = str(service.desired_state or "stopped").lower()
                if cleanup_failures:
                    target_service_status = SERVICE_STATUS_CHOICES.FAILED
                elif service.active_revision_id and desired_state == "running":
                    try:
                        restored, _failed, _observations = _swarm_process_group_health(
                            runtime, service, deploy=None
                        )
                    except Exception:
                        restored = False
                    target_service_status = (
                        SERVICE_STATUS_CHOICES.RUNNING
                        if restored
                        else SERVICE_STATUS_CHOICES.FAILED
                    )
                elif desired_state == "stopped":
                    target_service_status = SERVICE_STATUS_CHOICES.STOPPED
                else:
                    target_service_status = SERVICE_STATUS_CHOICES.FAILED
                if service.status != target_service_status:
                    StateManager.transition_service(
                        service.pk,
                        target_service_status,
                        update_fields={"task_id": None, "deploy_started": None},
                        allow_runtime_reconciliation=(
                            target_service_status == SERVICE_STATUS_CHOICES.RUNNING
                        ),
                        expected_lifecycle_generation=service.lifecycle_generation,
                    )
    except DeploymentLockError:
        logger.debug("Skipping stale recovery; service lock is still held service=%s", deploy.service_id)


def _recover_stale_running_deploys_swarm(policies) -> None:
    """Recover stale workers from the Swarm service/task state."""
    stale_after = int(policies.get("stale_worker_seconds", 120))
    cutoff = timezone.now() - timedelta(seconds=max(stale_after * 2, 60))
    candidates = (
        Deploy.objects.select_related("service", "revision")
        .filter(status=DeploymentStatusChoices.RUNNING)
        .filter(
            Q(worker_heartbeat_at__lt=cutoff)
            | Q(worker_heartbeat_at__isnull=True, started_at__lt=cutoff)
            | Q(
                worker_heartbeat_at__isnull=True,
                started_at__isnull=True,
                updated_at__lt=cutoff,
            )
        )
        .order_by("worker_heartbeat_at")[: int(policies.get("monitor_batch_size", 50))]
    )
    runtime = SwarmRuntime()
    for deploy in candidates:
        if _monitor_lease_lost():
            return
        try:
            service_name = deploy.service.get_docker_service_name()
            state = runtime.inspect_service(service_name)
            if state is None:
                _recover_stale_swarm_worker_without_ready_runtime(
                    deploy,
                    runtime,
                    reason="The primary Swarm service disappeared before the worker completed.",
                )
                continue
            group_ready, group_failed, _group_observations = _swarm_process_group_health(
                runtime, deploy.service, deploy=deploy
            )
            if not group_ready:
                reason = (
                    "The Swarm process group reached a terminal failed state after worker loss."
                    if group_failed
                    else (
                        "The worker heartbeat expired while the Swarm process group "
                        "remained pending or otherwise failed to converge."
                    )
                )
                _recover_stale_swarm_worker_without_ready_runtime(
                    deploy,
                    runtime,
                    reason=reason,
                )
                continue
            not_ready_after_lock = ""
            try:
                with acquire_service_deployment_lock(deploy.service_id):
                    current_deploy = (
                        Deploy.objects.select_related("service")
                        .filter(pk=deploy.pk)
                        .first()
                    )
                    if (
                        current_deploy is None
                        or current_deploy.status != DeploymentStatusChoices.RUNNING
                        or not _deploy_worker_is_stale(current_deploy, cutoff)
                    ):
                        continue
                    if str(
                        getattr(current_deploy.service, "desired_state", "stopped") or "stopped"
                    ).lower() != "running":
                        logger.info(
                            "Skipping stale Swarm recovery for deploy=%s because service desired_state is %s.",
                            current_deploy.pk,
                            current_deploy.service.desired_state,
                        )
                        continue

                    # The observation used to select this candidate may have
                    # changed while waiting for the advisory lock. Re-probe
                    # under the lock before declaring the deployment successful.
                    current_state = runtime.inspect_service(service_name)
                    if current_state is None:
                        not_ready_after_lock = (
                            "The primary Swarm service disappeared while stale recovery was being fenced."
                        )
                    else:
                        current_ready, current_failed, current_observations = (
                            _swarm_process_group_health(
                                runtime, current_deploy.service, deploy=current_deploy
                            )
                        )
                        if not current_ready:
                            not_ready_after_lock = (
                                "The Swarm process group was not ready after the stale worker lock was acquired."
                            )
                        else:
                            deploy = current_deploy
                            state = current_state
                            docker_service = runtime.client.services.get(service_name)
                            labels = ((docker_service.attrs or {}).get("Spec") or {}).get("Labels") or {}
                            if str(labels.get("passdeployer.deployment") or "") != str(deploy.pk):
                                logger.warning(
                                    "Stale deploy=%s no longer owns Swarm service=%s; finalizing the attempt without mutating the newer service.",
                                    deploy.pk,
                                    service_name,
                                )
                                _recover_stale_swarm_worker_without_ready_runtime(
                                    deploy,
                                    runtime,
                                    reason=(
                                        "The Swarm service is running under a different deployment identity; "
                                        "the stale attempt can no longer own or activate it."
                                    ),
                                )
                                continue
                            with transaction.atomic():
                                locked = Deploy.objects.select_for_update().select_related("service").filter(pk=deploy.pk).first()
                                if not locked or locked.status != DeploymentStatusChoices.RUNNING:
                                    continue
                                if str(getattr(locked.service, "desired_state", "stopped") or "stopped").lower() != "running":
                                    logger.info(
                                        "Skipping stale Swarm recovery for deploy=%s because service desired_state is %s.",
                                        locked.pk,
                                        locked.service.desired_state,
                                    )
                                    continue
                                revision = ensure_revision_for_deploy(locked)
                                current = get_authoritative_deploy(locked.service)
                                is_rollback = str(getattr(locked, "operation", "") or "").lower() == "rollback"
                                recovery_metadata = dict(getattr(locked, "recovery_metadata", None) or {})
                                expected_lifecycle_generation = None
                                expected_previous_deploy_id = None
                                expected_active_revision_id = None
                                enforce_previous_deploy = False
                                allow_active_revision_replacement = False
                                if is_rollback:
                                    expected_lifecycle_generation = recovery_metadata.get("expected_lifecycle_generation")
                                    expected_previous_deploy_id = str(
                                        recovery_metadata.get("expected_previous_deploy_id")
                                        or locked.previous_deploy_id
                                        or ""
                                    )
                                    expected_active_revision_id = str(
                                        recovery_metadata.get("expected_active_revision_id") or ""
                                    )
                                    if (
                                        expected_lifecycle_generation is None
                                        or int(locked.service.lifecycle_generation or 0) != int(expected_lifecycle_generation)
                                        or str(locked.service.task_id or "") != str(locked.execution_task_id or "")
                                        or str(getattr(current, "pk", "") or "") != expected_previous_deploy_id
                                        or str(locked.service.active_revision_id or "") != expected_active_revision_id
                                    ):
                                        logger.warning(
                                            "Refusing stale rollback recovery for deploy=%s: lifecycle owner or active revision changed.",
                                            locked.pk,
                                        )
                                        continue
                                    enforce_previous_deploy = True
                                    allow_active_revision_replacement = True
                                else:
                                    # During a normal replacement the previous
                                    # deployment remains authoritative until this
                                    # exact revision is activated. Accept only that
                                    # recorded predecessor, never an unrelated newer
                                    # deployment.
                                    expected_lifecycle_generation = locked.expected_lifecycle_generation
                                    expected_previous_deploy_id = str(locked.previous_deploy_id or "")
                                    expected_active_revision_id = str(locked.expected_active_revision_id or "")
                                    enforce_previous_deploy = True
                                    allow_active_revision_replacement = True
                                    current_id = str(getattr(current, "pk", "") or "")
                                    allowed_previous = {str(locked.pk), expected_previous_deploy_id}
                                    if current_id not in allowed_previous:
                                        logger.warning(
                                            "Refusing stale Swarm recovery for deploy=%s; "
                                            "authoritative deploy=%s is not the expected previous release=%s.",
                                            locked.pk,
                                            current_id or None,
                                            expected_previous_deploy_id or None,
                                        )
                                        continue
                                committed = StateManager.activate_revision_and_succeed(
                                    locked.pk,
                                    revision.revision_id,
                                    task_id=locked.execution_task_id or None,
                                    expected_lifecycle_generation=(
                                        int(expected_lifecycle_generation)
                                        if expected_lifecycle_generation is not None
                                        else None
                                    ),
                                    expected_previous_deploy_id=expected_previous_deploy_id,
                                    enforce_previous_deploy=enforce_previous_deploy,
                                    expected_active_revision_id=expected_active_revision_id,
                                    allow_active_revision_replacement=allow_active_revision_replacement,
                                    update_fields={
                                        "stage": "deployment_completed",
                                        "progress": 100,
                                        "status_message": "Deployment recovered from a running Swarm service after worker interruption.",
                                        "error_message": "",
                                        "health_status": "running",
                                        "container_status": "running",
                                    },
                                    event_payload={
                                        "event_id": str(uuid.uuid4()),
                                        "trace_id": str(locked.pk),
                                        "deployment_id": str(locked.pk),
                                        "service_id": str(locked.service_id),
                                        "revision_id": str(getattr(locked, "revision_id", "") or ""),
                                        "task_id": "stale-recovery",
                                        "event_type": "deployment.deployment_completed.info",
                                        "stage": "deployment_completed",
                                        "level": "info",
                                        "message": "Deployment recovered from a running Swarm service after worker interruption.",
                                        "progress": 100,
                                        "details": {"controlled_by": "stale_recovery", "health_status": "running"},
                                    },
                                )
                                if not committed:
                                    logger.info("Refusing stale Swarm recovery success for deploy=%s", locked.pk)
                                    continue
                                if is_rollback and locked.previous_deploy_id:
                                    Deploy.objects.filter(pk=locked.previous_deploy_id).update(
                                        rollback_status="succeeded",
                                        updated_at=timezone.now(),
                                    )
                                StateManager.transition_service(
                                    locked.service_id, SERVICE_STATUS_CHOICES.RUNNING,
                                    update_fields={"deployed_at": timezone.now(), "deploy_started": None, "task_id": None},
                                )

                if not_ready_after_lock:
                    _recover_stale_swarm_worker_without_ready_runtime(
                        deploy,
                        runtime,
                        reason=not_ready_after_lock,
                    )
            except DeploymentLockError:
                logger.debug(
                    "Skipping stale Swarm success recovery for deploy=%s because its service lock is still held.",
                    deploy.pk,
                )
        except Exception:
            logger.exception("Swarm stale deployment recovery failed for deploy=%s", deploy.pk)

def _reconcile_active_deploy(deploy: Deploy) -> None:
    if _monitor_lease_lost():
        return
    return _reconcile_active_deploy_swarm(deploy)


def _reconcile_active_deploy_swarm(deploy: Deploy) -> None:
    if _monitor_lease_lost():
        return
    runtime = SwarmRuntime()
    service_name = deploy.service.get_docker_service_name()
    try:
        state = runtime.inspect_service(service_name)
    except Exception as exc:
        # An unavailable Docker API is an observation failure, not evidence
        # that the application runtime is gone. Never mark the deployment
        # terminal solely because this monitor tick could not inspect Swarm.
        logger.warning("Failed to inspect Swarm service '%s': %s", service_name, exc)
        return
    if state is None:
        # The service can legitimately be missing during a user-driven stop or
        # an in-flight replacement. The lifecycle worker owns such mutations.
        return
    if _monitor_lease_lost():
        return
    running, group_failed, group_observations = _swarm_process_group_health(
        runtime, deploy.service, deploy=deploy
    )
    now = timezone.now()
    with transaction.atomic():
        locked = Deploy.objects.select_for_update().select_related("service").filter(pk=deploy.pk).first()
        if not locked or locked.status not in ACTIVE_DEPLOY_STATUSES or locked.cancel_requested:
            return
        if _monitor_lease_lost():
            return
        labels = dict(getattr(state, "labels", {}) or {})
        observed_release = str(labels.get("release.id") or "")
        observed_revision = str(labels.get("revision.id") or "")
        # Native Swarm runtime labels use the reusable Release primary key.
        # Deploy.release_id is only the historical per-attempt UUID.
        expected_release = str(
            getattr(locked, "release_reference_id", None)
            or getattr(locked, "release_id", "")
            or ""
        )
        expected_revision = str(getattr(locked, "revision_id", "") or "")
        if expected_release and observed_release and observed_release != expected_release:
            if _monitor_lease_lost():
                return
            current = {
                "reconciliation_required": True,
                "status_message": "Runtime release identity differs from the authoritative deployment.",
            }
            Deploy.objects.filter(pk=locked.pk).update(**current)
            logger.warning("Runtime release drift for deploy=%s expected=%s observed=%s", locked.pk, expected_release, observed_release)
            return
        if expected_revision and observed_revision and observed_revision != expected_revision:
            if _monitor_lease_lost():
                return
            Deploy.objects.filter(pk=locked.pk).update(
                reconciliation_required=True,
                status_message="Runtime revision identity differs from the authoritative deployment.",
                updated_at=now,
            )
            logger.warning("Runtime revision drift for deploy=%s expected=%s observed=%s", locked.pk, expected_revision, observed_revision)
            return

        current_policies = runtime_policies()
        if locked.status == "running":
            from deploy.base_images import deployment_phase_remaining_seconds
            remaining = deployment_phase_remaining_seconds(locked, now=now)
            if remaining is not None and remaining <= 0:
                if _monitor_lease_lost():
                    return
                mark_deploy_timeout(
                    deploy=locked,
                    container_exists=bool(state),
                    container_running=running,
                )
                return
        if locked.status == DeploymentStatusChoices.PENDING and running:
            StateManager.transition_deploy(
                locked.pk,
                DeploymentStatusChoices.RUNNING,
                update_fields={
                    "stage": "running",
                    "progress": max(locked.progress, 85),
                    "status_message": "Swarm service has a running task.",
                },
            )
            return
        if locked.status == DeploymentStatusChoices.RUNNING and not running:
            stage = (locked.stage or "").strip().lower()
            if stage in PRE_CONTAINER_STAGES or int(locked.progress or 0) < 85:
                return
            if not group_failed and not _swarm_has_terminal_runtime_failure(state):
                logger.warning(
                    "Swarm process group %s is not fully ready; waiting for desired replicas to converge: %s",
                    service_name,
                    group_observations,
                )
                return
            if _monitor_lease_lost():
                return
            mark_deploy_failed(
                deploy=locked,
                message="The Swarm service has no running task and no active restart attempt remains.",
                stage="swarm_service_not_running",
                details={
                    **_swarm_failure_details(runtime, service_name, state),
                    "process_group": group_observations,
                },
            )
            return
        if locked.status == DeploymentStatusChoices.ROLLING_BACK:
            if _monitor_lease_lost():
                return
            if running:
                mark_rollback_complete(locked)
            else:
                mark_rollback_failed(locked)


























