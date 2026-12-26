"""Desired-state and runtime reconciliation workflows for Docker Swarm services."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from core.global_settings.config import SERVICE_STATUS_CHOICES
from deployments.common.exceptions import DeploymentLockError, StaleDeploymentWorkerError
from deployments.common.resource_policy import runtime_limits
from deployments.core.state.manager import StateManager
from deployments.core.state.locks import acquire_service_deployment_lock
from deployments.core.swarm import SwarmRuntime
from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver
from deployments.planning import ConfigurationResolver, DeploymentPlanCompiler
from deployments.reconciliation import (
    DesiredRuntimeState,
    ReconciliationAction,
    ReconciliationExecutionContext,
    ReconciliationExecutor,
    ReconciliationPlanner,
)
from deployments.runtime import RuntimeIdentity, RuntimeHandle
from deploy.models import Deploy, DeploymentStatusChoices, BaseRuntimeImage
from services.models import Service
from services.lifecycle.authority import get_authoritative_deploy
from services.revisioning import materialize_revision_config

from .lease import _monitor_lease_lost
from .policies import ACTIVE_DEPLOY_STATUSES, ACTIVE_SERVICE_STATUSES, runtime_policies
from .runtime_observation import _swarm_process_group_health
from .actions import mark_service_running, mark_service_stopped

logger = logging.getLogger(__name__)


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
    """Drive the observed Swarm runtime toward Service.desired_state."""
    if _monitor_lease_lost():
        return False
    if _service_has_active_native_deployment(service):
        # The native deployment owns runtime mutation until it commits.
        logger.debug(
            "Skipping desired-state reconciliation for service %s while deployment owns runtime.",
            service.pk,
        )
        return False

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
        stop_needed = bool(
            state
            and (state.replicas_desired > 0 or state.replicas_running > 0)
        )
        if not stop_needed or service.status == SERVICE_STATUS_CHOICES.STOPPING:
            return False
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

def _reconcile_service_runtime(service: Service) -> None:
    if _monitor_lease_lost():
        return
    return _reconcile_service_runtime_swarm(service)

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
                desired_state == "running"
                and decision.action in {
                    ReconciliationAction.CREATE,
                    ReconciliationAction.UPDATE,
                    ReconciliationAction.REPAIR,
                }
            ):
                # The desired-state monitor is a separate Swarm mutation path;
                # it must not recreate or repair a paid runtime after its
                # owner's prepaid credit has been exhausted.
                from services.billing import service_has_start_credit

                try:
                    has_credit = service_has_start_credit(service)
                except Exception:
                    logger.exception(
                        "Cannot verify prepaid credit for monitor-driven runtime action service=%s; refusing the action.",
                        service.pk,
                    )
                    return
                if not has_credit:
                    logger.warning(
                        "Skipping monitor-driven Swarm %s for service=%s because owner credit is exhausted.",
                        decision.action.value,
                        service.pk,
                    )
                    return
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
