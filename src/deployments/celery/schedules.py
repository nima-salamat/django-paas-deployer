
from datetime import timedelta
import os
import logging
import threading
import time
import uuid
from contextvars import ContextVar
from functools import wraps

from celery import shared_task
from celery.result import AsyncResult
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from docker.errors import NotFound as DockerNotFound
from core.utils import make_uuid4

from core.global_settings.config import MAX_DEPLOY_TIME_MINUTE, SERVICE_STATUS_CHOICES
from deployments.core.manager.container_manager import Container
from deployments.core.swarm import SwarmRuntime, swarm_enabled
from deployments.core.state.manager import StateManager
from deployments.core.state.locks import acquire_service_deployment_lock
from deployments.common.exceptions import DeploymentLockError, StaleDeploymentWorkerError
from deploy.models import (
    Deploy,
    DeployLog,
    DeploymentStatusChoices,
    RollbackStatusChoices,
    BaseRuntimeImage,
)
from services.models import Service
from services.lifecycle.authority import get_authoritative_deploy
from services.revisioning import activate_revision_locked
from services.revisioning import ensure_revision_for_deploy, get_active_deploy, materialize_revision_config

from .monitoring.policies import ACTIVE_DEPLOY_STATUSES, ACTIVE_SERVICE_STATUSES, runtime_policies
from deployments.planning import ConfigurationResolver, DeploymentPlanCompiler
from deployments.common.resource_policy import runtime_limits
from deployments.reconciliation import (
    DesiredRuntimeState,
    ReconciliationAction,
    ReconciliationExecutionContext,
    ReconciliationExecutor,
    ReconciliationPlanner,
)
from deployments.runtime import RuntimeIdentity, RuntimeHandle
from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver
from .monitoring.actions import (
    mark_service_running,
    mark_service_stopped,
    mark_service_failed,
    mark_deploy_failed,
    mark_deploy_timeout,
    mark_rollback_complete,
    mark_rollback_failed,
)

logger = logging.getLogger(__name__)
_monitor_lease_loss: ContextVar[threading.Event | None] = ContextVar(
    "monitor_lease_loss", default=None
)


def _monitor_lease_lost() -> bool:
    event = _monitor_lease_loss.get()
    return bool(event and event.is_set())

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
SWARM_TRANSIENT_TASK_STATES = frozenset({
    "new", "pending", "assigned", "accepted",
    "preparing", "ready", "starting", "running",
})
SWARM_TERMINAL_TASK_STATES = frozenset({
    "failed", "rejected", "shutdown", "orphaned",
})

def _swarm_has_terminal_runtime_failure(state) -> bool:
    """True only when Swarm has no active restart/update path left."""
    if state is None:
        return True
    update_state = str(getattr(state, "update_state", "") or "").lower()
    if update_state in {"updating", "rollback_started", "rollback_paused"}:
        return False
    if update_state == "rollback_completed":
        return True

    desired = [
        task for task in (getattr(state, "tasks", ()) or ())
        if str(getattr(task, "desired_state", "") or "").lower() == "running"
    ]
    if not desired:
        # A desired-one service with an on-failure/any restart policy may be in
        # the gap between task attempts. Let Swarm create its replacement.
        restart_condition = str(
            getattr(state, "restart_condition", "") or ""
        ).lower()
        if restart_condition in {"on-failure", "any"}:
            return False
        return state.replicas_desired > 0

    if any(
        str(getattr(task, "state", "") or "").lower() in SWARM_TRANSIENT_TASK_STATES
        for task in desired
    ):
        return False

    if (
        str(getattr(state, "restart_condition", "") or "").lower()
        in {"on-failure", "any"}
        and any(
            str(getattr(task, "state", "") or "").lower() in SWARM_TERMINAL_TASK_STATES
            for task in desired
        )
    ):
        # The desired replica has a restart policy and a failed task is
        # present. Treat the interval before the replacement as a transient
        # runtime condition; once MaxAttempts is exhausted Swarm removes the
        # desired-running task and the no-desired branch above becomes terminal.
        return False

    return all(
        str(getattr(task, "state", "") or "").lower() in SWARM_TERMINAL_TASK_STATES
        for task in desired
    )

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
    if not swarm_enabled():
        return {"status": "disabled"}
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
    if not swarm_enabled() or not policies.get("recovery_enabled", True):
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
    if swarm_enabled():
        return _recover_stale_running_deploys_swarm(policies)
    """Converge stale workers only when external resources prove ownership.

    A service keeps its previous container under the canonical name during
    image build, so inspecting only ``container running/healthy`` is unsafe: it
    can describe the *previous* release rather than the stale deployment.
    """
    stale_after = int(policies.get("stale_worker_seconds", 120))
    cutoff = timezone.now() - timedelta(seconds=max(stale_after * 2, 60))
    candidates = (
        Deploy.objects.select_related("service")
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
    for deploy in candidates:
        if _monitor_lease_lost():
            return
        try:
            # A stale timestamp alone is not proof of worker death. A live
            # deployment holds this session-level lock for its full execution.
            with acquire_service_deployment_lock(deploy.service_id):
                service_name = deploy.service.get_docker_service_name()
                container = Container(service_name)
                runtime = container.inspect_runtime()
                labels = container.get_labels() if runtime.get("exists") else {}

                with transaction.atomic():
                    locked = (
                        Deploy.objects.select_for_update().select_related("service")
                        .filter(pk=deploy.pk).first()
                    )
                    if not locked or locked.status != DeploymentStatusChoices.RUNNING:
                        continue
                    if not _deploy_worker_is_stale(locked, cutoff):
                        continue

                    owner_task = str(locked.execution_task_id or "")
                    service = locked.service
                    stage = (locked.stage or "").strip().lower()
                    service_task_id = str(service.task_id or "")
                    if owner_task and service_task_id not in (owner_task, ""):
                        _finalize_superseded_stale_deploy(
                            locked,
                            "A newer worker owns the Service; the stale deployment was finalized without changing the Service.",
                        )
                        continue

                    expected_generation = locked.expected_lifecycle_generation
                    if (
                        expected_generation is not None
                        and int(service.lifecycle_generation or 0) != int(expected_generation)
                    ):
                        _finalize_superseded_stale_deploy(
                            locked,
                            "The Service lifecycle generation changed; stale deployment recovery did not touch the runtime.",
                        )
                        continue

                    if str(service.desired_state or "stopped").lower() != "running":
                        _finalize_superseded_stale_deploy(
                            locked,
                            "The Service no longer desires a running runtime; stale deployment recovery was cancelled.",
                        )
                        continue

                    expected_active_revision = str(locked.expected_active_revision_id or "")
                    actual_active_revision = str(service.active_revision_id or "")
                    allowed_active_revisions = {
                        expected_active_revision,
                        str(locked.revision_id or ""),
                    }
                    if actual_active_revision not in allowed_active_revisions:
                        _finalize_superseded_stale_deploy(
                            locked,
                            "The active Service revision changed; stale deployment recovery left the newer runtime untouched.",
                        )
                        continue

                    owned_by_deploy = str(labels.get("deployment.id") or "") == str(locked.pk)

                    # Only the activation boundary proves that readiness has already
                    # completed. A healthy canonical-name container during build/start
                    # may still be the previous release.
                    if owned_by_deploy and stage == "activation" and runtime.get("running") and runtime.get("health") in (None, "healthy"):
                        try:
                            locked = ensure_revision_for_deploy(locked)
                        except Exception:
                            logger.exception("Could not materialize revision for stale deployment %s", locked.pk)
                            continue
                        current_active = get_authoritative_deploy(service)
                        current_selected = current_active.pk if current_active else None
                        if current_selected != locked.pk:
                            expected_previous = locked.previous_deploy_id
                            if current_selected != expected_previous:
                                logger.warning(
                                    "Refusing stale activation recovery for deploy=%s: active deploy changed from expected=%s to=%s",
                                    locked.pk, expected_previous, current_selected,
                                )
                                continue
                            activate_revision_locked(service, locked.revision_id)

                        StateManager.transition_deploy_system_terminal(
                            locked.pk,
                            DeploymentStatusChoices.SUCCEEDED,
                            update_fields={
                                "stage": "deployment_completed",
                                "progress": 100,
                                "status_message": "Deployment recovered after worker interruption; activation had already completed.",
                                "error_message": "",
                                "health_status": "healthy",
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
                                "message": "Deployment recovered after worker interruption; activation had already completed.",
                                "progress": 100,
                                "details": {"controlled_by": "stale_recovery", "health_status": "healthy"},
                            },
                        )
                        StateManager.transition_service(
                            locked.service_id, SERVICE_STATUS_CHOICES.RUNNING,
                            update_fields={"deployed_at": timezone.now(), "deploy_started": None, "task_id": None},
                        )
                        logger.warning("Recovered stale activated deploy %s as succeeded.", locked.pk)
                        continue

                    # If the canonical container belongs to the stale deployment
                    # but activation has not been committed, remove only that
                    # replacement and attempt to restore the recorded previous
                    # deployment resource. Never touch an unrelated/newer resource.
                    if owned_by_deploy and stage in {"container_creation", "container_startup", "health_check"}:
                        if runtime.get("exists"):
                            try:
                                container.stop(timeout=5)
                            except Exception:
                                pass
                            try:
                                container.remove()
                            except Exception as exc:
                                logger.warning("Failed to remove stale replacement container for deploy=%s: %s", locked.pk, exc)

                        restored = False
                        previous_id = locked.previous_deploy_id
                        if previous_id:
                            previous_resources = Container.find_owned(
                                deployment_id=str(previous_id), service_id=str(service.pk), all=True,
                            )
                            for previous in previous_resources:
                                try:
                                    previous_name = previous.name
                                    previous_obj = Container(previous_name)
                                    previous_obj.rename(service_name)
                                    restored = True
                                    break
                                except Exception as exc:
                                    logger.warning("Unable to restore previous deployment resource %s: %s", previous.name, exc)
                        if restored:
                            logger.warning("Rolled back stale deploy %s to previous deployment %s.", locked.pk, previous_id)
                            StateManager.transition_deploy_system_terminal(
                                locked.pk,
                                DeploymentStatusChoices.ROLLED_BACK,
                                update_fields={
                                    "stage": "rollback",
                                    "progress": 100,
                                    "status_message": "Deployment worker stopped before activation; previous deployment restored.",
                                    "error_message": "",
                                },
                                event_payload={
                                    "event_id": str(uuid.uuid4()),
                                    "trace_id": str(locked.pk),
                                    "deployment_id": str(locked.pk),
                                    "service_id": str(locked.service_id),
                                    "revision_id": str(getattr(locked, "revision_id", "") or ""),
                                    "task_id": "stale-recovery",
                                    "event_type": "deployment.rollback.info",
                                    "stage": "rollback",
                                    "level": "info",
                                    "message": "Deployment worker stopped before activation; previous deployment restored.",
                                    "progress": 100,
                                    "details": {"controlled_by": "stale_recovery", "previous_deploy_id": str(previous_id or "")},
                                },
                            )
                            StateManager.transition_service(
                                locked.service_id, SERVICE_STATUS_CHOICES.RUNNING,
                                update_fields={"deployed_at": timezone.now(), "deploy_started": None, "task_id": None},
                            )
                        else:
                            message = (
                                "Deployment worker stopped before activation and the previous deployment "
                                "could not be restored automatically."
                            )
                            StateManager.transition_deploy_system_terminal(
                                locked.pk,
                                DeploymentStatusChoices.FAILED,
                                update_fields={
                                    "stage": "worker_lost",
                                    "progress": 100,
                                    "status_message": message,
                                    "error_message": message,
                                },
                                event_payload={
                                    "event_id": str(uuid.uuid4()),
                                    "trace_id": str(locked.pk),
                                    "deployment_id": str(locked.pk),
                                    "service_id": str(locked.service_id),
                                    "revision_id": str(getattr(locked, "revision_id", "") or ""),
                                    "task_id": "stale-recovery",
                                    "event_type": "deployment.worker_lost.error",
                                    "stage": "worker_lost",
                                    "level": "error",
                                    "message": message,
                                    "progress": 100,
                                    "details": {"controlled_by": "stale_recovery", "previous_deploy_id": str(previous_id or "")},
                                },
                            )
                            StateManager.transition_service(
                                locked.service_id, SERVICE_STATUS_CHOICES.FAILED,
                                update_fields={"deploy_started": None, "task_id": None},
                            )
                        continue

                    # Pre-container or otherwise ambiguous crashes are never inferred
                    # as success from the old canonical container. Fail closed.
                    message = (
                        "Deployment worker stopped responding before activation. "
                        "The platform could not prove that the replacement deployment became active."
                    )
                    StateManager.transition_deploy_system_terminal(
                        locked.pk,
                        DeploymentStatusChoices.FAILED,
                        update_fields={
                            "stage": "worker_lost",
                            "progress": 100,
                            "status_message": message,
                            "error_message": message,
                            "health_status": runtime.get("health") or "unknown",
                            "container_status": runtime.get("status") or "unknown",
                        },
                        event_payload={
                            "event_id": str(uuid.uuid4()),
                            "trace_id": str(locked.pk),
                            "deployment_id": str(locked.pk),
                            "service_id": str(locked.service_id),
                            "revision_id": str(getattr(locked, "revision_id", "") or ""),
                            "task_id": "stale-recovery",
                            "event_type": "deployment.worker_lost.error",
                            "stage": "worker_lost",
                            "level": "error",
                            "message": message,
                            "progress": 100,
                            "details": {
                                "controlled_by": "stale_recovery",
                                "health_status": runtime.get("health") or "unknown",
                                "container_status": runtime.get("status") or "unknown",
                            },
                        },
                    )
                    if service.status not in (SERVICE_STATUS_CHOICES.STOPPED, SERVICE_STATUS_CHOICES.FAILED):
                        StateManager.transition_service(
                            locked.service_id, SERVICE_STATUS_CHOICES.FAILED,
                            update_fields={"deploy_started": None, "task_id": None},
                        )
                    logger.error("Marked stale deploy %s failed without inferring success from an unrelated container.", locked.pk)

        except DeploymentLockError:
            logger.debug(
                "Skipping stale Docker recovery; service still has an active worker lock service=%s",
                deploy.service_id,
            )
        except Exception:
            logger.exception("Stale deployment recovery failed for deploy=%s", deploy.pk)



def _expected_swarm_process_replicas(
    service: Service,
    deploy: Deploy | None = None,
) -> dict[str, int] | None:
    """Resolve the process names and replica counts required by the immutable revision.

    Swarm's current desired replica count is not the application's desired
    configuration. Comparing running==Swarm desired alone can hide an
    accidental scale-down (for example, a revision requires 3 web replicas
    but the Swarm service was manually reduced to 1/1).
    """
    revision = (
        getattr(deploy, "revision", None)
        if deploy is not None
        else None
    ) or getattr(service, "active_revision", None)
    if revision is None:
        return {}

    try:
        graph = __import__(
            "deployments.core.runtime_graph",
            fromlist=["ServiceRuntimeGraph"],
        ).ServiceRuntimeGraph.from_revision(revision)
        base_name = str(service.get_docker_service_name())
        platform = str(
            getattr(getattr(service, "plan", None), "platform", "") or ""
        ).strip().lower()
        try:
            from deployments.core.db_deployer import DB_PLATFORMS
            is_database_service = platform in DB_PLATFORMS
        except Exception:
            is_database_service = False

        expected: dict[str, int] = {}
        for process in (getattr(graph, "processes", ()) or ()):
            if not bool(getattr(process, "enabled", True)):
                continue
            process_name = str(getattr(process, "name", "") or "web").strip().lower()
            process_type = str(getattr(process, "process_type", "") or "").strip().lower()
            is_database_process = (
                is_database_service
                or process_type == "database"
            )
            runtime_name = (
                base_name
                if process_name == "web" or is_database_process
                else f"{base_name}-{process_name}"
            )
            replicas = int(getattr(process, "replicas", 1) or 1)
            if replicas < 1:
                raise ValueError(
                    f"Enabled process {process_name!r} has invalid replica count {replicas}."
                )
            expected[runtime_name] = replicas
        if not expected:
            raise ValueError("The immutable revision contains no enabled runtime processes.")
        return expected
    except Exception:
        logger.warning(
            "Could not derive the expected Swarm process graph for service=%s; "
            "runtime observations cannot prove configuration convergence.",
            service.pk,
            exc_info=True,
        )
        return None


def _swarm_process_group_health(
    runtime,
    service: Service,
    deploy: Deploy | None = None,
) -> tuple[bool, bool, list[dict]]:
    """Observe every managed process service and all of its desired replicas.

    The service-level runtime is a process graph, not necessarily a single
    Swarm service. A deployment is ready only when every managed process has
    all desired replicas running. API inspection failures are observations
    of unknown state, never proof that a process has failed.
    """
    try:
        names = runtime.service_names_for_service(str(service.pk))
    except Exception:
        logger.warning(
            "Could not enumerate Swarm process services for service=%s.",
            service.pk,
            exc_info=True,
        )
        return False, False, []

    expected = _expected_swarm_process_replicas(service, deploy)
    if expected is None:
        return False, False, [{
            "name": service.get_docker_service_name(),
            "configuration_unknown": True,
            "ready": False,
            "terminal_failure": False,
        }]
    if expected:
        missing_names = sorted(set(expected) - set(names))
        unexpected_names = sorted(set(names) - set(expected))
    else:
        missing_names = []
        unexpected_names = []
    names_to_inspect = sorted(set(names) | set(expected))
    if not names_to_inspect:
        names_to_inspect = [service.get_docker_service_name()]

    ready = not missing_names and not unexpected_names
    terminal_failure = False
    observations = []
    for name in names_to_inspect:
        try:
            state = runtime.inspect_service(name)
        except Exception:
            logger.warning(
                "Could not inspect Swarm process service %s for service=%s.",
                name,
                service.pk,
                exc_info=True,
            )
            return False, False, observations

        if state is None:
            ready = False
            observations.append({
                "name": str(name),
                "missing": True,
                "replicas_expected": expected.get(str(name)),
                "terminal_failure": False,
                "ready": False,
                "unexpected_process": str(name) in unexpected_names,
            })
            continue

        desired = int(getattr(state, "replicas_desired", 0) or 0)
        running = int(getattr(state, "replicas_running", 0) or 0)
        expected_replicas = expected.get(str(name))
        healthcheck_configured = bool(getattr(state, "healthcheck_configured", False))
        healthy = sum(
            1
            for task in (getattr(state, "tasks", ()) or ())
            if str(getattr(task, "health_status", "") or "").lower() == "healthy"
        )
        process_ready = (
            desired > 0
            and running == desired
            and (expected_replicas is None or desired == expected_replicas)
            and (not healthcheck_configured or healthy >= desired)
            and str(name) not in unexpected_names
        )
        ready = ready and process_ready
        failed = _swarm_has_terminal_runtime_failure(state)
        terminal_failure = terminal_failure or failed
        observations.append({
            "name": str(name),
            "replicas_desired": desired,
            "replicas_expected": expected_replicas,
            "replicas_running": running,
            "unexpected_process": str(name) in unexpected_names,
            "healthcheck_configured": healthcheck_configured,
            "healthy_replicas": healthy,
            "ready": process_ready,
            "terminal_failure": failed,
            "update_state": getattr(state, "update_state", None),
        })
    return ready, terminal_failure, observations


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
    if swarm_enabled():
        return _reconcile_active_deploy_swarm(deploy)
    """
    Reconcile a single deployment in pipeline (pending/running/rolling_back).

    Rules:
      - pending + container running → running
      - pending + timeout → failed (deploy + service)
      - running + container missing → failed
      - running + container not running → failed
      - rolling_back + container running → rollback complete
      - rolling_back + container missing → rollback failed
    """
    container_name = deploy.service.get_docker_service_name()
    container = Container(container_name)

    try:
        runtime = container.inspect_runtime()
        exists = runtime.get("exists", False)
        is_running = runtime.get("running", False)
        status_raw = runtime.get("status", "missing")
        exit_code = runtime.get("exit_code")
    except Exception as exc:
        logger.warning("Failed to inspect container '%s': %s", container_name, exc)
        exists = False
        is_running = False
        status_raw = "error"

    if _monitor_lease_lost():
        return

    now = timezone.now()

    with transaction.atomic():
        locked = (
            Deploy.objects
            .select_related("service")
            .select_for_update()
            .filter(pk=deploy.pk)
            .first()
        )
        if not locked:
            return
        if locked.status not in ACTIVE_DEPLOY_STATUSES:
            return  # already terminal, skip
        if locked.cancel_requested:
            # Cancellation/timeout is owned by the deployment worker. Do not
            # let the monitor race it by declaring a second terminal failure.
            return

        if _monitor_lease_lost():
            return

        service = locked.service

        # 1. Timeout check. The phase deadline is authoritative:
        # base-image wait has its own budget; application work gets a fresh
        # deployment budget after base readiness.
        if locked.status == "running":
            from deploy.base_images import deployment_phase_remaining_seconds
            remaining = deployment_phase_remaining_seconds(locked, now=now)
            if remaining is not None and remaining <= 0:
                if _monitor_lease_lost():
                    return
                mark_deploy_timeout(
                    deploy=locked,
                    container_exists=exists,
                    container_running=is_running,
                )
                return

        # 2. Pending deployment
        if locked.status == DeploymentStatusChoices.PENDING:
            if is_running:
                if _monitor_lease_lost():
                    return
                StateManager.transition_deploy(
                    locked.pk,
                    DeploymentStatusChoices.RUNNING,
                    update_fields={
                        "stage": "running",
                        "progress": max(locked.progress, 50),
                        "status_message": "Container is running.",
                    },
                )
                refreshed = Deploy.objects.get(pk=locked.pk)
                create_deploy_log(
                    refreshed,
                    stage="running",
                    message="Deployment container is running.",
                    progress=refreshed.progress,
                )
            return

        # 3. Running deployment
        # IMPORTANT: Deploy.status is set to RUNNING as soon as the Celery task
        # starts — long before a container exists (image build can take minutes).
        # Only treat a missing/dead container as failure once we are past the
        # build/prepare stages (or progress indicates container should exist).
        if locked.status == DeploymentStatusChoices.RUNNING:
            if not is_running:
                stage_name = (locked.stage or "").strip().lower()
                progress = int(locked.progress or 0)
                still_building = (
                    stage_name in PRE_CONTAINER_STAGES
                    or progress < 85
                )
                if still_building:
                    # Let the worker finish; timeout handler covers stuck builds.
                    logger.debug(
                        "Deploy %s still in pre-container stage=%s progress=%s; "
                        "skipping missing-container fail",
                        locked.pk,
                        stage_name,
                        progress,
                    )
                    return

                stage = "container_missing" if not exists else "container_not_running"
                message = (
                    "Deployment container no longer exists."
                    if not exists
                    else f"Deployment container is not running (status: {status_raw})."
                )
                if _monitor_lease_lost():
                    return
                mark_deploy_failed(
                    deploy=locked,
                    message=message,
                    stage=stage,
                    details={
                        "container_exists": exists,
                        "container_status": status_raw,
                        "exit_code": exit_code,
                        "deploy_stage": stage_name,
                        "deploy_progress": progress,
                    },
                )
            return

        # 4. Rollback
        if locked.status == DeploymentStatusChoices.ROLLING_BACK:
            if _monitor_lease_lost():
                return
            if is_running:
                mark_rollback_complete(locked)
            else:
                mark_rollback_failed(locked)
            return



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

def _service_platform(service: Service, deploy: Deploy | None = None) -> str:
    """Resolve the deployment platform from the immutable deploy config first."""
    config = getattr(deploy, "config", None) if deploy is not None else None
    if isinstance(config, dict):
        from deployments.common import parse_config
        config = parse_config(config)
    else:
        config = {}
    return str(
        (config or {}).get("platform")
        or getattr(getattr(service, "plan", None), "platform", "")
        or ""
    ).strip().lower()


def _is_database_service(service: Service, deploy: Deploy | None = None) -> bool:
    from deployments.core.db_deployer import DB_PLATFORMS
    return _service_platform(service, deploy) in DB_PLATFORMS


def _queue_desired_state_deployment(service: Service, deploy: Deploy) -> None:
    """Re-dispatch an unavailable service through its platform-specific worker."""
    if _monitor_lease_lost():
        return
    from deployments.celery.tasks import deploy as app_deploy, run_db_deploy
    from deployments.core.db_deployer import DB_PLATFORMS

    platform = _service_platform(service, deploy)
    task = run_db_deploy if platform in DB_PLATFORMS else app_deploy
    StateManager.transition_service(
        service.pk,
        SERVICE_STATUS_CHOICES.QUEUED,
        update_fields={"deploy_started": timezone.now()},
    )
    task.delay(str(deploy.pk))
    logger.info(
        "Queued desired-state %s deployment for service %s from revision %s.",
        "database" if task is run_db_deploy else "application",
        service.pk,
        deploy.revision_id,
    )


def _reconcile_desired_state(service: Service) -> bool:
    """Drive observed runtime toward Service.desired_state."""
    if _monitor_lease_lost():
        return False
    if swarm_enabled() and _service_has_active_native_deployment(service):
        # A native deployment owns runtime mutation until it commits a terminal
        # state. Never queue a stop/start reconciliation from a stale Service
        # projection while that deployment is applying its revision.
        logger.debug(
            "Skipping desired-state reconciliation for service %s while deployment owns runtime.",
            service.pk,
        )
        return False
    if swarm_enabled():
        runtime = SwarmRuntime()
        try:
            state = runtime.inspect_service(service.get_docker_service_name())
            running = bool(
                state
                and state.replicas_desired > 0
                and state.replicas_running == state.replicas_desired
            )
        except Exception as exc:
            logger.warning("Swarm desired-state inspection failed for service %s: %s", service.pk, exc)
            return False
        desired = str(getattr(service, "desired_state", "stopped") or "stopped").lower()
        if desired == "stopped":
            # A service with desired replicas but no running task is still an
            # active Swarm resource and must be scaled to zero.
            stop_needed = bool(
                state
                and (state.replicas_desired > 0 or state.replicas_running > 0)
            )
            if not stop_needed:
                return False
            if service.status != SERVICE_STATUS_CHOICES.STOPPING:
                try:
                    if _monitor_lease_lost():
                        return False
                    from deployments.celery.tasks import stop as stop_service
                    stop_service.apply_async(
                        args=[str(service.pk)],
                        kwargs={
                            "expected_lifecycle_generation": int(
                                getattr(service, "lifecycle_generation", 0) or 0
                            ),
                        },
                    )
                    return True
                except Exception:
                    logger.exception("Could not queue Swarm stop reconciliation for service %s", service.pk)
            return False
        if desired == "running" and not running and service.status not in ACTIVE_SERVICE_STATUSES:
            revision_deploy = get_authoritative_deploy(service)
            if revision_deploy and revision_deploy.status in {
                DeploymentStatusChoices.SUCCEEDED,
                DeploymentStatusChoices.FAILED,
                DeploymentStatusChoices.CANCELLED,
            }:
                try:
                    _queue_desired_state_deployment(service, revision_deploy)
                    return True
                except Exception:
                    logger.exception("Could not queue Swarm desired-state deployment for service %s", service.pk)
        return False

    desired = str(getattr(service, "desired_state", "stopped") or "stopped").lower()
    container_name = service.get_docker_service_name()
    container = Container(container_name)
    try:
        runtime = container.inspect_runtime()
        running = bool(runtime.get("running"))
    except Exception as exc:
        logger.warning("Desired-state inspection failed for service %s: %s", service.pk, exc)
        return False

    if desired == "stopped":
        if not running:
            return False
        if service.status != SERVICE_STATUS_CHOICES.STOPPING:
            try:
                if _monitor_lease_lost():
                    return False
                from deployments.celery.tasks import stop as stop_service
                stop_service.delay(str(service.pk))
                logger.info("Queued stop reconciliation for service %s.", service.pk)
                return True
            except Exception:
                logger.exception("Could not queue stop reconciliation for service %s.", service.pk)
        return False

    if desired == "running":
        if running or service.status in ACTIVE_SERVICE_STATUSES:
            return False
        revision_deploy = get_active_deploy(service)
        if revision_deploy is None:
            return False
        if revision_deploy.status not in {
            DeploymentStatusChoices.SUCCEEDED,
            DeploymentStatusChoices.FAILED,
            DeploymentStatusChoices.CANCELLED,
        }:
            return False
        try:
            _queue_desired_state_deployment(service, revision_deploy)
            return True
        except Exception:
            logger.exception("Could not queue desired-state deployment for service %s", service.pk)
    return False


def _reconcile_service_runtime(service: Service) -> None:
    if _monitor_lease_lost():
        return
    if swarm_enabled():
        _reconcile_service_runtime_swarm(service)
        return
    """
    Reconcile a service's DB status against the real container state.

    This scan catches container death after deploy succeeded, stuck
    queued/deploying/stopping services, and unexpected container loss.

    Rules:
      - succeeded + container running → running
      - succeeded + container dead → failed (or stopped if user initiated)
      - queued/deploying + container running → running
      - queued/deploying + timeout → failed
      - running + container not running → failed
      - stopping + container not running → stopped
      - stopping + timeout → failed (force stop/remove)
    """
    container_name = service.get_docker_service_name()
    container = Container(container_name)

    try:
        runtime = container.inspect_runtime()
        exists = runtime.get("exists", False)
        is_running = runtime.get("running", False)
        status_raw = runtime.get("status", "missing")
        exit_code = runtime.get("exit_code")
    except Exception as exc:
        logger.warning("Failed to inspect container '%s': %s", container_name, exc)
        exists = False
        is_running = False
        status_raw = "error"

    if _monitor_lease_lost():
        return

    now = timezone.now()
    deploy = get_active_deploy(service)

    with transaction.atomic():
        # Do NOT select_related("selected_deploy") with select_for_update:
        # selected_deploy is nullable → LEFT OUTER JOIN → Postgres rejects
        # FOR UPDATE on the nullable side of an outer join.
        locked = (
            Service.objects
            .select_for_update()
            .filter(pk=service.pk)
            .first()
        )
        if not locked:
            return
        if locked.status not in ACTIVE_SERVICE_STATUSES:
            return  # terminal or not monitored

        # Resolve the active revision separately; selected_deploy is only a
        # legacy fallback inside get_active_deploy().
        deploy = get_active_deploy(locked)

        # ------------------------------------------------------------------
        # RUNNING (or SUCCEEDED legacy) → verify container is still up
        # ------------------------------------------------------------------
        if locked.status in (SERVICE_STATUS_CHOICES.RUNNING, SERVICE_STATUS_CHOICES.SUCCEEDED):
            if not is_running:
                message = f"Service container is not running (status: {status_raw})."
                if _monitor_lease_lost():
                    return
                mark_service_failed(
                    service=locked,
                    message=message,
                    deploy=deploy,
                    details={
                        "container_exists": exists,
                        "container_status": status_raw,
                        "exit_code": exit_code,
                    },
                )
            elif locked.status == SERVICE_STATUS_CHOICES.SUCCEEDED:
                # Legacy succeeded row — upgrade to running
                if _monitor_lease_lost():
                    return
                mark_service_running(locked, deploy=deploy)
            return

        # ------------------------------------------------------------------
        # QUEUED / DEPLOYING
        # ------------------------------------------------------------------
        if locked.status in (SERVICE_STATUS_CHOICES.QUEUED, SERVICE_STATUS_CHOICES.DEPLOYING):
            # Stuck timeout
            if locked.deploy_started:
                minutes_elapsed = (now - locked.deploy_started).total_seconds() / 60.0
                if minutes_elapsed >= int(policies["queued_timeout_minutes"]):
                    if _monitor_lease_lost():
                        return
                    mark_service_failed(
                        service=locked,
                        message="Service stuck in queue/deploying beyond timeout.",
                        deploy=deploy,
                        details={
                            "container_exists": exists,
                            "container_running": is_running,
                            "elapsed_minutes": round(minutes_elapsed, 1),
                        },
                    )
                    return

            # Container already running → transition to running
            if is_running:
                if _monitor_lease_lost():
                    return
                mark_service_running(locked, deploy=deploy)
            return

        # ------------------------------------------------------------------
        # STOPPING
        # ------------------------------------------------------------------
        if locked.status == SERVICE_STATUS_CHOICES.STOPPING:
            if not is_running:
                if _monitor_lease_lost():
                    return
                mark_service_stopped(locked, deploy=deploy)
                return

            # Stop timeout — container still running after grace period
            if locked.deploy_started:
                minutes_elapsed = (now - locked.deploy_started).total_seconds() / 60.0
                if minutes_elapsed >= int(policies["stop_timeout_minutes"]):
                    if _monitor_lease_lost():
                        return
                    try:
                        container.stop(timeout=5)
                        container.remove()
                    except Exception as exc:
                        logger.warning("Force stop failed for '%s': %s", container_name, exc)
                    mark_service_stopped(locked, deploy=deploy)
            return


def _native_reconciliation_plan(
    service: Service,
    deploy: Deploy | None,
    selection,
):
    if deploy is None or not getattr(deploy, "revision_id", None):
        return None
    release = None
    try:
        from deploy.models import Release
        # active_revision is the authority, not the historical Release FK on
        # revision.source_deploy. A Rollback creates a new immutable Release
        # for the same revision and retires the prior release; reconciliation
        # must always use the most recently promoted artifact/runtime spec.
        release = (
            Release.objects
            .filter(
                service_id=service.pk,
                revision_id=deploy.revision_id,
                status="promoted",
            )
            .select_related("artifact", "revision")
            .order_by("-promoted_at", "-created_at")
            .first()
        )
    except Exception:
        release = None
    if release is None:
        explicit_release = getattr(deploy, "release_reference", None)
        explicit_status = str(getattr(explicit_release, "status", "") or "").lower()
        is_rollback_attempt = str(getattr(deploy, "operation", "") or "").lower() == "rollback"
        if (
            explicit_release is not None
            and (
                explicit_status == "promoted"
                or (is_rollback_attempt and explicit_status == "ready")
            )
        ):
            # A rollback attempt is intentionally bound to a prepared immutable
            # Release clone. Use that exact target while it is READY; ordinary
            # reconciliation must never resurrect a retired historical FK.
            release = explicit_release
    revision = getattr(service, "active_revision", None) or getattr(deploy, "revision", None)
    if revision is None:
        return None
    graph = __import__("deployments.core.runtime_graph", fromlist=["ServiceRuntimeGraph"]).ServiceRuntimeGraph.from_revision(revision)
    config = materialize_revision_config(revision)
    runtime_options = dict(config.get("runtime_options") or {})
    resolved = ConfigurationResolver().resolve(
        platform_policy={
            "resource_limits": runtime_limits(getattr(service, "plan", None)),
            "max_replicas": int(getattr(getattr(service, "plan", None), "max_replicas", 8) or 8),
        },
        revision_snapshot={
            "environment": dict(config.get("environment") or config.get("env") or {}),
            "runtime_options": runtime_options,
            "networks": list(getattr(graph, "networks", ()) or ()),
            "volumes": list(getattr(graph, "volumes", ()) or ()),
            "endpoints": [
                {
                    "name": endpoint.name,
                    "target_port": endpoint.target_port,
                    "published_port": endpoint.published_port,
                    "protocol": endpoint.protocol,
                    "exposure": endpoint.exposure,
                    "hostname": endpoint.hostname,
                    "path": endpoint.path,
                    "tls": endpoint.tls,
                    "enabled": endpoint.enabled,
                    "process": endpoint.process,
                    "metadata": dict(endpoint.metadata),
                }
                for endpoint in (getattr(graph, "endpoints", ()) or ())
            ],
            "health_policy": dict(
                config.get("health_policy")
                or runtime_options.get("healthcheck")
                or {}
            ),
            "rollout_policy": dict(config.get("rollout_policy") or {}),
            "release_spec": dict(config.get("release_spec") or (getattr(release, "release_command", {}) or {})),
            "labels": dict(config.get("labels") or {}),
        },
    )
    identity = RuntimeIdentity(
        service_id=str(service.pk),
        deployment_id=str(getattr(deploy, "pk", "") or "") or None,
        revision_id=str(getattr(revision, "pk", "") or "") or None,
        process_name="web",
        runtime_name=service.get_docker_service_name(),
    )
    image_ref = (
        str(getattr(getattr(release, "artifact", None), "image_ref", "") or "")
        or str(getattr(deploy, "image_ref", "") or "")
    )
    if not image_ref:
        return None
    plan = DeploymentPlanCompiler().compile(
        identity=identity,
        graph=graph,
        selection=selection,
        resolved=resolved,
        image_ref=image_ref,
    )
    return __import__("dataclasses").replace(
        plan,
        artifact_digest=str(getattr(getattr(release, "artifact", None), "digest", "") or getattr(deploy, "image_digest", "") or ""),
        release_id=str(getattr(release, "pk", "") or "") or None,
        release_spec=dict(getattr(release, "release_command", {}) or plan.release_spec),
        rollout_policy=dict(getattr(release, "rollout_policy", {}) or plan.rollout_policy),
        health_policy=dict(getattr(release, "health_policy", {}) or plan.health_policy),
    )


def _service_has_active_native_deployment(service: Service) -> bool:
    """Return whether an active deployment worker currently owns runtime mutation."""
    return Deploy.objects.filter(
        service_id=service.pk,
        status__in=ACTIVE_DEPLOY_STATUSES,
        cancel_requested=False,
    ).exists()


def _reconcile_service_runtime_swarm(service: Service) -> None:
    if _monitor_lease_lost():
        return

    try:
        with acquire_service_deployment_lock(service.pk):
            if _monitor_lease_lost():
                return
            locked = (
                Service.objects
                .select_related("active_revision")
                .filter(pk=service.pk)
                .first()
            )
            if locked is None:
                return
            # Everything below must operate on the row re-read after the
            # per-service advisory lock is acquired. The monitor input may be stale.
            service = locked
            # DeploymentLifecycleExecutor owns runtime mutation while an attempt is
            # active. The service-level reconciler must not invent a second plan from
            # the pre-activation state (active_revision can still point to the previous
            # release or be empty).
            if _service_has_active_native_deployment(service):
                logger.debug(
                    "Skipping service runtime reconciliation for %s while an active deployment owns the runtime.",
                    service.pk,
                )
                return

            db_deploy = get_authoritative_deploy(service)
            if _is_database_service(service, db_deploy):
                logger.debug(
                    "Skipping generic Swarm reconciliation for database service=%s; DBDeployer owns its runtime.",
                    service.pk,
                )
                return

            resolver = DjangoRuntimeSelectionResolver()
            selection = resolver.resolve(
                service=service,
                revision=getattr(service, "active_revision", None),
                deployment=get_authoritative_deploy(service),
                probe=True,
            )
            runtime = resolver.registry.resolve_adapter(selection)
            service_name = service.get_docker_service_name()
            deploy = get_authoritative_deploy(service)
            backend_runtime = getattr(runtime, "runtime", None) or runtime

            def cleanup_stopped_task_containers() -> None:
                if _monitor_lease_lost():
                    return
                cleanup = getattr(
                    backend_runtime,
                    "cleanup_stopped_task_containers",
                    None,
                )
                if not callable(cleanup):
                    return
                try:
                    summary = cleanup(str(service.pk))
                    if summary.get("removed"):
                        logger.info(
                            "Runtime reconciliation removed %s stale stopped task container(s) for service=%s.",
                            summary["removed"],
                            service.pk,
                        )
                    if summary.get("failed"):
                        logger.warning(
                            "Runtime reconciliation could not remove %s stale stopped task container(s) for service=%s.",
                            summary["failed"],
                            service.pk,
                        )
                except Exception:
                    # Runtime inspection/status repair must not fail because
                    # best-effort removal of historical task containers failed.
                    logger.warning(
                        "Runtime reconciliation could not clean stopped task containers for service=%s.",
                        service.pk,
                        exc_info=True,
                    )

            # Cleanup is independent of readiness/health observation. A
            # broken application may still have fully inspectable terminal
            # task containers even when runtime observation cannot determine
            # the current state.
            if _monitor_lease_lost():
                return
            cleanup_stopped_task_containers()

            try:
                observed = runtime.inspect(
                    RuntimeIdentity(
                        service_id=str(service.pk),
                        deployment_id=str(getattr(deploy, "pk", "") or "") or None,
                        revision_id=str(getattr(getattr(service, "active_revision", None), "pk", "") or "") or None,
                        process_name="web",
                        runtime_name=service_name,
                    )
                )
            except Exception as exc:
                logger.warning("Swarm runtime observation failed for service %s: %s", service.pk, exc)
                return
            if _monitor_lease_lost():
                return

            desired_state = str(getattr(service, "desired_state", "") or "").lower()
            if desired_state not in {"running", "stopped"}:
                desired_state = (
                    "stopped"
                    if service.status in {SERVICE_STATUS_CHOICES.STOPPING, SERVICE_STATUS_CHOICES.STOPPED}
                    else "running"
                )

            if desired_state == "running":
                backend_runtime = getattr(runtime, "runtime", None) or runtime
                group_ready, _group_failed, process_group = _swarm_process_group_health(
                    backend_runtime,
                    service,
                    deploy=deploy,
                )
                if not group_ready:
                    from dataclasses import replace
                    from deployments.runtime.observations import RuntimeObservedStatus

                    observed = replace(
                        observed,
                        status=RuntimeObservedStatus.DEGRADED,
                        details={
                            **dict(observed.details or {}),
                            "process_group": process_group,
                            "process_group_ready": False,
                        },
                    )

            desired = DesiredRuntimeState(
                service_id=str(service.pk),
                revision_id=str(getattr(getattr(service, "active_revision", None), "pk", "") or "") or None,
                desired_state=desired_state,
                runtime_name=service_name,
                metadata={
                    "readiness_timeout": int(runtime_policies().get("queued_timeout_minutes", 10) or 10) * 60,
                },
            )
            plan = None
            try:
                if desired_state == "running" and deploy is not None:
                    plan = _native_reconciliation_plan(service, deploy, selection)
            except Exception:
                logger.exception("Could not construct native reconciliation plan for service %s", service.pk)
                return

            if plan is not None:
                desired = __import__("dataclasses").replace(
                    desired,
                    required_capabilities=plan.required_capabilities,
                )
            elif desired_state == "running" and observed.status.value != "missing":
                # An existing runtime without a reconstructable native plan is not
                # safely actionable. Treat it as manual intervention instead of
                # reaching ReconciliationExecutor with an invalid None plan.
                logger.warning(
                    "Skipping Swarm runtime reconciliation for service=%s: no native DeploymentPlan could be reconstructed.",
                    service.pk,
                )
                return

            decision = ReconciliationPlanner().decide(desired, observed, selection)
            if (
                decision.action in {
                    ReconciliationAction.CREATE,
                    ReconciliationAction.UPDATE,
                    ReconciliationAction.REPAIR,
                }
                and plan is None
            ):
                logger.warning(
                    "Skipping Swarm reconciliation for service=%s action=%s: "
                    "no native DeploymentPlan is available (observed=%s).",
                    service.pk,
                    decision.action.value,
                    observed.status.value,
                )
                return

            generation = getattr(service, "lifecycle_generation", 0)

            def _journal_reconciled_resources(*, state, plan=None, handle=None, error=""):
                if deploy is None:
                    return
                from deploy.models import DeploymentResource

                identity = getattr(plan, "identity", None) if plan is not None else None
                name_factory = getattr(identity, "resource_name", None)
                base_name = str(name_factory() if callable(name_factory) else "").strip()
                runtime_options = dict(getattr(plan, "runtime_options", {}) or {})
                processes = list(runtime_options.get("processes") or ())
                handle_metadata = dict(getattr(handle, "metadata", {}) or {})
                service_ids = dict(handle_metadata.get("service_ids") or {})
                if not base_name and handle is not None:
                    base_name = str(getattr(handle, "resource_name", "") or "").strip()
                if not processes and base_name:
                    processes = [{"name": "web", "enabled": True}]
                for process in processes:
                    if not isinstance(process, dict) or process.get("enabled", True) is False:
                        continue
                    process_name = str(process.get("name") or "web").strip().lower()
                    name = base_name if process_name == "web" else f"{base_name}-{process_name}"
                    if not name:
                        continue
                    runtime_id = str(
                        service_ids.get(name)
                        or (getattr(handle, "runtime_id", "") if process_name == "web" else "")
                        or ""
                    )
                    with transaction.atomic():
                        current_service = Service.objects.select_for_update().filter(pk=service.pk).first()
                        if (
                            current_service is None
                            or int(current_service.lifecycle_generation or 0) != int(generation or 0)
                            or str(current_service.active_revision_id or "") != str(desired.revision_id or "")
                        ):
                            raise StaleDeploymentWorkerError(
                                "Cannot journal reconciliation resources after service ownership changed."
                            )
                        DeploymentResource.objects.update_or_create(
                            deployment_id=deploy.pk,
                            kind="runtime_service",
                            name=name[:255],
                            defaults={
                                "runtime_id": runtime_id[:255],
                                "state": str(state)[:32],
                                "owned": True,
                                "metadata": {
                                    "service_id": str(service.pk),
                                    "deployment_id": str(deploy.pk),
                                    "revision_id": str(desired.revision_id or ""),
                                    "operation_key": (
                                        f"reconcile:{service.pk}:generation:{generation}:"
                                        f"revision:{desired.revision_id or 'none'}"
                                    ),
                                    "source": "desired_state_reconciliation",
                                },
                                "last_error": str(error or "")[:2000],
                            },
                        )

            logger.info(
                "Swarm reconciliation decision service=%s action=%s reason=%s",
                service.pk,
                decision.action.value,
                decision.reason_code,
            )

            if decision.action in {
                ReconciliationAction.CONVERGED,
                ReconciliationAction.BLOCKED,
                ReconciliationAction.MANUAL_INTERVENTION,
            }:
                if decision.action is ReconciliationAction.BLOCKED:
                    logger.warning(
                        "Swarm reconciliation blocked service=%s reason=%s details=%s",
                        service.pk, decision.reason_code, decision.details,
                    )
                with transaction.atomic():
                    if _monitor_lease_lost():
                        return
                    locked = Service.objects.select_for_update().filter(pk=service.pk).first()
                    if not locked:
                        return
                    if (
                        int(getattr(locked, "lifecycle_generation", 0) or 0)
                        != int(generation or 0)
                        or str(locked.active_revision_id or "")
                        != str(desired.revision_id or "")
                    ):
                        return
                    if (
                        decision.action is ReconciliationAction.CONVERGED
                        and desired_state == "running"
                        and locked.status != SERVICE_STATUS_CHOICES.RUNNING
                    ):
                        mark_service_running(
                            locked,
                            deploy=get_authoritative_deploy(locked),
                            allow_runtime_reconciliation=True,
                            expected_lifecycle_generation=generation,
                            expected_active_revision_id=desired.revision_id,
                            expected_desired_state="running",
                        )
                return

            context = ReconciliationExecutionContext(
                service_id=str(service.pk),
                lifecycle_generation=generation,
                active_revision_id=desired.revision_id,
                owns_execution=lambda sid=str(service.pk), gen=generation: (
                    Service.objects.filter(
                        pk=sid, lifecycle_generation=gen,
                    ).exists()
                    and not Deploy.objects.filter(
                        service_id=sid,
                        status__in=ACTIVE_DEPLOY_STATUSES,
                        cancel_requested=False,
                    ).exists()
                ),
                current_generation=lambda sid=str(service.pk): Service.objects.filter(
                    pk=sid
                ).values_list("lifecycle_generation", flat=True).first(),
                current_active_revision=lambda sid=str(service.pk): Service.objects.filter(
                    pk=sid
                ).values_list("active_revision_id", flat=True).first(),
                journal_runtime_resources=_journal_reconciled_resources,
                cancellation_requested=lambda sid=str(service.pk): (
                    str(Service.objects.filter(pk=sid).values_list("desired_state", flat=True).first() or "").lower()
                    != "running"
                    if desired_state == "running"
                    else False
                ),
            )

            handle = None
            if decision.action is ReconciliationAction.STOP:
                handle = RuntimeHandle(
                    backend=selection.backend,
                    identity=observed.identity,
                    runtime_id=observed.runtime_id,
                    resource_name=observed.identity.resource_name(),
                )
            try:
                if _monitor_lease_lost():
                    return
                result = ReconciliationExecutor().execute(
                    decision,
                    desired=desired,
                    selection=selection,
                    runtime=runtime,
                    context=context,
                    plan=plan,
                    handle=handle,
                )
            except Exception as exc:
                logger.exception(
                    "Swarm reconciliation execution failed service=%s action=%s reason=%s",
                    service.pk, decision.action.value, decision.reason_code,
                )
                return

            if result is None:
                return
            with transaction.atomic():
                if _monitor_lease_lost():
                    return
                locked = Service.objects.select_for_update().filter(pk=service.pk).first()
                if not locked:
                    return
                if (
                    int(getattr(locked, "lifecycle_generation", 0) or 0)
                    != int(generation or 0)
                    or str(locked.active_revision_id or "")
                    != str(desired.revision_id or "")
                ):
                    logger.info(
                        "Skipping stale reconciliation projection service=%s generation=%s revision=%s",
                        service.pk, generation, desired.revision_id,
                    )
                    return
                if decision.action is ReconciliationAction.STOP and result.success:
                    mark_service_stopped(locked, deploy=get_authoritative_deploy(locked))
                elif result.success and decision.action in {
                    ReconciliationAction.CREATE,
                    ReconciliationAction.UPDATE,
                    ReconciliationAction.REPAIR,
                }:
                    mark_service_running(
                        locked,
                        deploy=get_authoritative_deploy(locked),
                        allow_runtime_reconciliation=True,
                        expected_lifecycle_generation=generation,
                        expected_active_revision_id=desired.revision_id,
                        expected_desired_state="running",
                    )



        # ---- (removed old handlers, replaced by monitoring.actions) ----

    except DeploymentLockError:
        logger.debug(
            "Skipping Swarm service runtime reconciliation for %s because "
            "the per-service deployment lock is held.",
            service.pk,
        )


def _reconcile_base_runtime_builds(policies: dict) -> None:
    """Recover base-image rows whose builder disappeared or exceeded the operator timeout."""
    cutoff = timezone.now() - timedelta(
        minutes=int(policies["base_image_build_timeout_minutes"])
    )
    stale = BaseRuntimeImage.objects.filter(
        status=BaseRuntimeImage.Status.BUILDING,
        build_started_at__lt=cutoff,
    ).order_by("build_started_at")[: int(policies["monitor_batch_size"])]
    for row in stale:
        if _monitor_lease_lost():
            return
        try:
            previous_task_id = str(row.build_task_id or "")
            # retry_pending is still part of the same bounded base-image phase.
            # Once the deadline is exceeded, the build owner must be fenced
            # and waiters must be released rather than waiting indefinitely.
            updated = BaseRuntimeImage.objects.filter(
                pk=row.pk,
                status=BaseRuntimeImage.Status.BUILDING,
                build_started_at__lt=cutoff,
                build_task_id=row.build_task_id,
            ).update(
                status=BaseRuntimeImage.Status.FAILED,
                build_task_id="",
                build_owner_deployment_id="",
                last_error="Base image build exceeded its operator-owned lifecycle timeout.",
                last_error_details={
                    "stage": "base_image",
                    "exception_type": "BaseImageTimeout",
                    "technical_message": "Base image build exceeded its operator-owned lifecycle timeout.",
                    "retry_pending": False,
                    "base_image_ref": row.image_ref,
                    "resource_policy_source": "server_owned",
                    "docker_api_reached": None,
                },
                build_completed_at=timezone.now(),
                updated_at=timezone.now(),
            )
            if updated and previous_task_id:
                try:
                    from celery import current_app
                    current_app.control.revoke(previous_task_id, terminate=False)
                except Exception:
                    logger.warning(
                        "Could not revoke stale base-image Celery task id=%s ref=%s.",
                        previous_task_id,
                        row.image_ref,
                        exc_info=True,
                    )
            if updated and policies["recovery_enabled"]:
                # A later deployment/admin rebuild can safely claim the row again.
                logger.warning("Recovered stale base-image build row %s (%s)", row.pk, row.image_ref)
        except Exception:
            logger.exception("Failed to reconcile stale base-image row %s", row.pk)
