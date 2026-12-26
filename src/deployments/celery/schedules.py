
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

from .monitoring.runtime_observation import (
    _expected_swarm_process_replicas,
    _swarm_has_terminal_runtime_failure,
    _swarm_process_group_health,
)
from .monitoring.lease import _monitor_lease_loss, _monitor_lease_lost
from .monitoring.recovery import (
    _swarm_failure_details,
    _finalize_pending_cancellations,
    _retry_orphaned_queued_deploys,
    _deploy_worker_is_stale,
    _recover_stale_pending_deploys,
    _finalize_superseded_stale_deploy,
    _recover_stale_running_deploys,
    _recover_stale_swarm_worker_without_ready_runtime,
    _recover_stale_running_deploys_swarm,
    _reconcile_active_deploy,
    _reconcile_active_deploy_swarm,
)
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
























































