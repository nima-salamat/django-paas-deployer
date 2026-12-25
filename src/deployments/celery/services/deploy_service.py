"""Django application boundary for Swarm-only deployment execution.

The application boundary composes immutable revision state into a native
DeploymentPlan and delegates sequencing to DeploymentLifecycleExecutor and
RuntimeContract. There is no standalone Docker deployment fallback.
"""

from __future__ import annotations

import logging
import os
import re
import traceback

from deploy.models import Deploy  # type: ignore
from django.db.utils import InterfaceError, OperationalError
from deploy.deployment_state import DjangoDeploymentState  # type: ignore
from core.global_settings.config import default_ports  # type: ignore
from deployments.core.types import EndpointSpec, NetworkSpec, VolumeSpec
from deployments.core.runtime_graph import ServiceRuntimeGraph
from deployments.core.state.locks import acquire_service_deployment_lock
from deployments.core.state.manager import StateManager
from services.models import Service, Volume  # type: ignore
from services.revisioning import ensure_revision_for_deploy, activate_revision_locked, materialize_revision_config, mark_revision_failed

from deployments.common import parse_config, as_bool, as_int
from deployments.common.docker_identity import canonical_image_tag
from deployments.common.deadline import DeploymentDeadline
from deployments.common.deployment_profile import normalize_profile
from deployments.common.resource_policy import runtime_limits, worker_count as derive_worker_count, build_limits
from deployments.common.config import (
    suggest_worker_count,
    apply_workers_to_command,
    parse_workers_from_command,
)
from deployments.common.exceptions import (
    DeploymentError,
    InvalidServiceStateError,
    OrchestratorDeploymentError,
    DeploymentValidationError,
    DeploymentCancelled,
    to_deployment_error,
)
from deployments.planning import ConfigurationResolver, DeploymentPlanCompiler
from deployments.application.context import DeploymentExecutionContext, DeploymentExecutionEvent
from deployments.application.lifecycle import DeploymentLifecycleExecutor
from deployments.application.strategies import CallbackDeploymentStrategy
from deployments.infrastructure.django_lifecycle import DjangoDeploymentLifecycleStore
from deployments.core.dockerfile import DockerfileGenerator
from deployments.core.converter import convert_zip_to_tar
from deployments.core.types import DeploymentConfig, DeploymentEvent
from deployments.planning.runtime_spec import RuntimeSpec
from deployments.planning.policies import ReleaseSpec
from deployments.runtime import RuntimeBackend, RuntimeIdentity
from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver
from deployments.runtime.errors import RuntimeUnavailableError

from ..service_status import ServiceStateManager
from ..validators import DeploymentValidator
from ..helpers import DeploymentHelper

from .deployment_pipeline import (
    DeploymentExecutionPipeline,
    _apply_explicit_docker_source_process_override,
    _docker_safe_tag,
    _docker_tag_from_deploy,
    _enforce_catalog_dockerfile_entrypoint_contract,
    _ensure_legacy_app_public_endpoint,
    _merge_revision_runtime_environment,
    _native_swarm_image_tag,
    _preserve_revision_build_files,
)

logger = logging.getLogger(__name__)











class DeployService:
    def _deployment_pipeline(self) -> DeploymentExecutionPipeline:
        pipeline = getattr(self, "_deployment_pipeline_instance", None)
        if pipeline is None:
            pipeline = DeploymentExecutionPipeline()
            self._deployment_pipeline_instance = pipeline
        return pipeline

    """Orchestrates deployment execution flows coupled with state logging."""

    def execute(
        self,
        deploy_id: int,
        *,
        task_id: str | None = None,
        allow_owned_retry: bool = False,
        force_rebuild: bool = False,
    ) -> None:
        # 1. Acquire the per-service advisory lock BEFORE touching the
        #    row state.  This prevents two deploys for the same Service
        #    from racing even if the row-lock transaction boundary is
        #    in the wrong place.
        try:
            deploy_item = (
                Deploy.objects
                .select_related("service")
                .filter(pk=deploy_id)
                .first()
            )
            if deploy_item is None:
                logger.warning("Deploy %s does not exist; aborting.", deploy_id)
                return
            service_id = deploy_item.service_id
        except (OperationalError, InterfaceError) as exc:
            logger.exception("Transient database failure pre-fetching deploy %s.", deploy_id)
            raise DeploymentError(
                "Deployment could not be loaded because the database is temporarily unavailable.",
                stage="deployment_prefetch",
                recoverable=True,
                code="DEPLOYMENT_PREFETCH_DATABASE_UNAVAILABLE",
                category="transient_database_error",
                technical_message=f"Database prefetch failed ({type(exc).__name__}).",
                user_message="Deployment processing will be retried because the database is temporarily unavailable.",
                details={"exception_type": type(exc).__name__},
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected failure pre-fetching deploy %s.", deploy_id)
            raise to_deployment_error(exc, stage="deployment_prefetch") from exc

        try:
            with acquire_service_deployment_lock(service_id) as deployment_lock:
                self._execute_locked(
                    deploy_id,
                    service_id,
                    task_id=task_id,
                    allow_owned_retry=allow_owned_retry,
                    force_rebuild=bool(force_rebuild),
                    deployment_lock=deployment_lock,
                )
        except InvalidServiceStateError as exc:
            logger.info("Skipped deploy execution for ID %s: %s", deploy_id, str(exc))
            return

        except Exception as exc:
            # Do not turn a deterministic deployment bug into an invisible
            # worker-side log.  DeploymentError instances retain their retry
            # classification; unexpected exceptions are translated to a
            # non-recoverable internal platform error for the Celery boundary.
            translated = to_deployment_error(exc, stage="deployment_lock")
            logger.exception(
                "Deploy %s could not complete its deployment lock boundary: %s",
                deploy_id, translated.technical_message,
            )
            raise translated from exc

    def _execute_locked(
        self,
        deploy_id: int,
        service_id: int,
        *,
        task_id: str | None = None,
        allow_owned_retry: bool = False,
        force_rebuild: bool = False,
        deployment_lock=None,
    ) -> None:
        try:
            deploy_item = ServiceStateManager.lock_and_get_deployment(
                deploy_id,
                task_id=task_id,
                allow_owned_retry=allow_owned_retry,
            )
        except InvalidServiceStateError as exc:
            logger.info("Skipped deploy execution for ID %s: %s", deploy_id, str(exc))
            return

        if getattr(deploy_item, "_worker_recovery_exhausted", False):
            committed = StateManager.transition_deploy_system_terminal(
                deploy_item.pk,
                DeploymentStatusChoices.FAILED,
                update_fields={
                    "stage": "worker_recovery_exhausted",
                    "progress": 100,
                    "status_message": "Deployment recovery limit was exceeded after repeated worker loss.",
                    "error_message": "The worker repeatedly exited before completing the deployment.",
                    "reconciliation_required": True,
                    "cleanup_status": "pending",
                },
                expected_execution_task_id=str(task_id or ""),
                expected_lifecycle_generation=deploy_item.expected_lifecycle_generation,
                project_service=False,
                event_payload={
                    "event_id": str(uuid.uuid4()),
                    "trace_id": str(deploy_item.pk),
                    "deployment_id": str(deploy_item.pk),
                    "service_id": str(deploy_item.service_id),
                    "revision_id": str(deploy_item.revision_id or ""),
                    "task_id": str(task_id or ""),
                    "event_type": "deployment.worker_recovery_exhausted.error",
                    "stage": "worker_recovery_exhausted",
                    "level": "error",
                    "message": "Deployment recovery limit was exceeded after repeated worker loss.",
                    "progress": 100,
                    "details": {"recovery_attempts": deploy_item.worker_recovery_attempts},
                },
            )
            if committed:
                try:
                    StateManager.transition_service(
                        service_id,
                        "failed",
                        update_fields={"task_id": None, "deploy_started": None},
                        expected_lifecycle_generation=deploy_item.expected_lifecycle_generation,
                    )
                except InvalidServiceStateError:
                    logger.info("Service projection changed during exhausted worker recovery deploy=%s", deploy_item.pk)
            return

        # Preserve the lifecycle intent recorded by the caller. A Stop request
        # may have advanced lifecycle_generation while this worker was waiting.
        # Capture the service lifecycle generation at execution start.
        # intents bump this generation and invalidate an in-flight deployment.
        expected_lifecycle_generation = getattr(
            deploy_item, "expected_lifecycle_generation", None
        )
        if expected_lifecycle_generation is None:
            raise DeploymentValidationError(
                "Deployment has no persisted lifecycle intent generation.",
                stage="deployment_fence",
                code="DEPLOYMENT_INTENT_GENERATION_MISSING",
                user_message="This deployment request is stale and must be queued again.",
            )
        expected_lifecycle_generation = int(expected_lifecycle_generation)
        actual_lifecycle_generation = int(
            getattr(deploy_item.service, "lifecycle_generation", 0) or 0
        )
        if actual_lifecycle_generation != expected_lifecycle_generation:
            StateManager.transition_deploy_system_terminal(
                deploy_item.pk,
                DeploymentStatusChoices.CANCELLED,
                update_fields={
                    "stage": "stale_intent",
                    "progress": 100,
                    "status_message": "Deployment was superseded by a newer service lifecycle intent.",
                    "error_message": "Lifecycle generation changed before worker execution.",
                    "reconciliation_required": True,
                },
                event_payload={
                    "event_id": str(uuid.uuid4()),
                    "trace_id": str(deploy_item.pk),
                    "deployment_id": str(deploy_item.pk),
                    "service_id": str(deploy_item.service_id),
                    "revision_id": str(deploy_item.revision_id or ""),
                    "task_id": str(task_id or ""),
                    "event_type": "deployment.cancelled.warning",
                    "stage": "stale_intent",
                    "level": "warning",
                    "message": "Deployment was superseded by a newer service lifecycle intent.",
                    "progress": 100,
                    "details": {
                        "expected_lifecycle_generation": expected_lifecycle_generation,
                        "actual_lifecycle_generation": actual_lifecycle_generation,
                    },
                },
                expected_execution_task_id=str(task_id or ""),
                project_service=False,
            )
            return

        # Credit is checked again inside the execution worker. The API guard
        # may have passed before this task sat in the broker queue while other
        # services consumed the same account balance.
        from services.billing import service_has_start_credit
        if not service_has_start_credit(deploy_item.service):
            raise DeploymentValidationError(
                "The service owner no longer has available credit for this paid runtime.",
                stage="billing",
                code="INSUFFICIENT_BALANCE",
                user_message="The service owner has no available credit. Add credit before starting this paid service.",
                details={
                    "service_id": str(service_id),
                    "reason": "insufficient_balance",
                },
            )
        container_name = deploy_item.service.get_docker_service_name()
        state_tracker = DjangoDeploymentState(deploy_item)
        StateManager.heartbeat_deploy(deploy_item.pk, task_id=task_id, stage="starting")

        if deploy_item.cancel_requested:
            state_tracker.finish(
                MockOrchestratorResult(
                    success=False,
                    stage="cancelled",
                    message="Deployment cancelled before execution.",
                    status="cancelled",
                )
            )
            ServiceStateManager.sync_legacy_stopped(service_id)
            return

        started = state_tracker.start()
        if started is False:
            ServiceStateManager.sync_legacy_stopped(service_id)
            return

        try:
            StateManager.heartbeat_deploy(deploy_item.pk, task_id=task_id, stage="preparing")

            # A deployment executes an immutable ServiceRevision snapshot.
            # Keep Deploy.config as a compatibility input during migration,
            # but stop treating it as the runtime source of truth.
            deploy_item = ensure_revision_for_deploy(deploy_item)
            deploy_item.refresh_from_db(fields=["revision"])
            if deploy_item.revision_id is None:
                raise DeploymentValidationError(
                    "Deployment could not create a service revision snapshot.",
                    stage="revision",
                    user_message="The deployment configuration could not be snapshotted.",
                )

            previous_deploy_id = getattr(deploy_item, "previous_deploy_id", None)
            def _activate_deployment() -> None:
                from django.db import transaction
                from services.lifecycle.authority import get_authoritative_deploy
                from django.utils import timezone
                from services.models import Service

                with transaction.atomic():
                    service = Service.objects.select_for_update().get(pk=service_id)
                    current_deploy = Deploy.objects.select_for_update().get(pk=deploy_item.pk)
                    if current_deploy.cancel_requested or str(current_deploy.status).lower() == "cancelled":
                        raise DeploymentCancelled(
                            "Deployment cancellation was requested before activation.",
                            stage="cancelled",
                            user_message="Deployment was cancelled before activation.",
                            details={"deploy_id": deploy_item.pk, "service_id": service_id},
                        )

                    actual_lifecycle_generation = int(
                        getattr(service, "lifecycle_generation", 0) or 0
                    )
                    if actual_lifecycle_generation != expected_lifecycle_generation:
                        raise InvalidServiceStateError(
                            "Service lifecycle changed while this deployment was preparing to activate.",
                            details={
                                "expected_lifecycle_generation": expected_lifecycle_generation,
                                "actual_lifecycle_generation": actual_lifecycle_generation,
                                "service_id": service_id,
                            },
                        )

                    expected_active_revision_id = str(
                        getattr(deploy_item, "expected_active_revision_id", "") or ""
                    )
                    actual_active_revision_id = str(service.active_revision_id or "")
                    if actual_active_revision_id != expected_active_revision_id:
                        raise InvalidServiceStateError(
                            "Active revision changed while this deployment was preparing to activate.",
                            details={
                                "expected_active_revision_id": expected_active_revision_id,
                                "actual_active_revision_id": actual_active_revision_id,
                                "service_id": service_id,
                            },
                        )

                    # Activation is idempotent for the same immutable revision.
                    # A duplicate delivery or a recovery path may have already
                    # committed this exact revision. That is not a conflicting
                    # deployment and must not turn a successful Swarm rollout
                    # into a false failure.
                    if str(service.active_revision_id or "") == str(deploy_item.revision_id):
                        Service.objects.filter(pk=service_id).update(
                            desired_state="running",
                        )
                        logger.info(
                            "Activation already committed for deploy=%s revision=%s service=%s.",
                            deploy_item.pk, deploy_item.revision_id, service_id,
                        )
                        return

                    # Use the authoritative active_revision pointer only.
                    # Do not call the legacy get_active_deploy() bridge here:
                    # it can mutate active_revision while merely resolving
                    # selected_deploy, which makes the concurrency fence report
                    # a change that was not an actual competing activation.
                    active_deploy = get_authoritative_deploy(service)
                    current = active_deploy.pk if active_deploy else None
                    if current != previous_deploy_id:
                        raise InvalidServiceStateError(
                            "Active revision changed while this deployment was preparing to activate.",
                            details={
                                "expected_previous_deploy": previous_deploy_id,
                                "actual_active_deploy": current,
                                "actual_active_revision": str(service.active_revision_id or ""),
                                "deploy_revision": str(deploy_item.revision_id or ""),
                            },
                        )

                    activate_revision_locked(service, deploy_item.revision_id)
                    Service.objects.filter(pk=service_id).update(
                        desired_state="running",
                    )

                logger.info(
                    "Activated deploy=%s revision=%s for service=%s",
                    deploy_item.pk, deploy_item.revision_id, service_id,
                )

            result = self._process_deployment(
                deploy_item, container_name, state_tracker, task_id=task_id,
                activation_callback=_activate_deployment,
                force_rebuild=bool(force_rebuild),
                deployment_lock=deployment_lock,
            )
            if deploy_item.revision_id and getattr(result, "status", None) in {"failed", "cancelled"}:
                mark_revision_failed(deploy_item.revision_id)
            # Synchronize legacy Service state only from the deployment state
            # that was actually committed. A stale worker must not mark the
            # service RUNNING after another deployment has won activation.
            final = Deploy.objects.select_related("service").filter(pk=deploy_item.pk).values(
                "status", "service__active_revision_id"
            ).first()
            if not final:
                logger.warning("Deploy %s disappeared before final service sync.", deploy_id)
                return
            final_status = final.get("status")
            active_revision_id = final.get("service__active_revision_id")
            if final_status == "cancelled":
                ServiceStateManager.sync_legacy_stopped(service_id)
            elif (
                final_status == "succeeded"
                and str(active_revision_id or "") == str(deploy_item.revision_id)
            ):
                # If rollback itself failed, surface that — don't claim success.
                if getattr(result, "rollback_failed", False):
                    logger.error(
                        "Deploy %s succeeded in starting the new container but "
                        "a previous rollback attempt failed; operator review required.",
                        deploy_id,
                    )
                ServiceStateManager.sync_legacy_success(service_id, deploy_id=deploy_item.pk)
            elif final_status == "failed":
                ServiceStateManager.sync_legacy_failure(service_id, deploy_id=deploy_item.pk)
            else:
                logger.info(
                    "Skipping legacy service sync for deploy=%s status=%s active_revision=%s; "
                    "worker may be stale or another deployment may be authoritative.",
                    deploy_id, final_status, active_revision_id,
                )
            logger.info("Completed deploy cycle for container: %s", container_name)

        except Exception as exc:
            traceback_text = traceback.format_exc()
            translated = to_deployment_error(
                exc,
                stage=getattr(exc, "stage", None) or "deployment",
            )
            # Native lifecycle execution may already have durably retained a
            # recoverable failure as RUNNING/retry_pending. Do not convert that
            # owned retry into a terminal revision failure here; Celery owns
            # the retry budget and the final task boundary marks it failed only
            # after retries are exhausted.
            if getattr(deploy_item, "revision_id", None) and not translated.recoverable:
                try:
                    mark_revision_failed(deploy_item.revision_id)
                except Exception:
                    logger.exception("Failed to mark revision %s as failed", deploy_item.revision_id)
            logger.error(
                "Deployment critical failure on %s: code=%s stage=%s technical=%s",
                container_name,
                translated.code,
                translated.stage,
                translated.technical_message,
                exc_info=True,
            )
            try:
                from deployments.observability import capture_exception
                capture_exception(
                    exc,
                    tags={
                        "deployment_id": str(deploy_item.pk),
                        "service_id": str(service_id),
                        "revision_id": str(getattr(deploy_item, "revision_id", "") or ""),
                        "task_id": str(task_id or ""),
                        "stage": translated.stage,
                        "error_code": translated.code,
                        "error_category": translated.category,
                    },
                    context={"failure": translated.failure_metadata},
                )
            except Exception:
                logger.debug("Sentry deployment diagnostics unavailable.", exc_info=True)

            # A lower layer may already have produced a terminal result (for
            # example _process_deployment raises after orchestrator.finish()).
            # In that case persist diagnostics silently and DO NOT emit another
            # user-facing terminal failure event.
            retry_pending_owned = bool(
                translated.recoverable
                and task_id
                and Deploy.objects.filter(
                    pk=deploy_item.pk,
                    status="running",
                    stage="retry_pending",
                    execution_task_id=str(task_id),
                    cancel_requested=False,
                    service__task_id=str(task_id),
                ).exists()
            )
            if retry_pending_owned or state_tracker.deploy.status in {"failed", "cancelled"}:
                state_tracker.record_exception(translated, traceback_text)
            else:
                state_tracker.finish(
                    MockOrchestratorResult(
                        success=False,
                        stage=translated.stage,
                        message=translated.user_message,
                        error=translated.technical_message,
                    ),
                    exception=translated,
                    traceback_text=traceback_text,
                )
            final_state = (
                Deploy.objects.filter(pk=deploy_item.pk)
                .values(
                    "status",
                    "stage",
                    "execution_task_id",
                    "cancel_requested",
                    "service__task_id",
                )
                .first()
            )
            final_status = str((final_state or {}).get("status") or "")
            retry_pending_owned = bool(
                translated.recoverable
                and task_id
                and final_state
                and final_status == "running"
                and final_state.get("stage") == "retry_pending"
                and final_state.get("execution_task_id") == str(task_id)
                and not final_state.get("cancel_requested")
                and final_state.get("service__task_id") == str(task_id)
            )
            if retry_pending_owned:
                logger.info(
                    "Preserving retry-pending deployment and service ownership for deploy=%s task=%s.",
                    deploy_item.pk,
                    task_id,
                )
            elif final_status not in {"cancelled", "succeeded", "rolled_back"}:
                failure_details = dict(getattr(translated, "details", {}) or {})
                rollback_restored_active_revision = bool(
                    failure_details.get("rollback_performed")
                    and failure_details.get("rollback_ready")
                    and not failure_details.get("rollback_failed")
                    and str(getattr(deploy_item, "expected_active_revision_id", "") or "")
                )
                if rollback_restored_active_revision:
                    try:
                        StateManager.transition_service(
                            service_id,
                            SERVICE_STATUS_CHOICES.RUNNING,
                            update_fields={
                                "desired_state": "running",
                                "task_id": None,
                                "deploy_started": None,
                            },
                            allow_runtime_reconciliation=True,
                            expected_lifecycle_generation=deploy_item.expected_lifecycle_generation,
                            expected_active_revision_id=str(
                                deploy_item.expected_active_revision_id
                            ),
                            expected_desired_state="running",
                        )
                    except InvalidServiceStateError:
                        logger.info(
                            "Could not restore the Service projection after rollback because newer lifecycle intent won: deploy=%s",
                            deploy_item.pk,
                        )
                else:
                    ServiceStateManager.sync_legacy_failure(service_id, deploy_id=deploy_item.pk)
            else:
                logger.info(
                    "Skipping legacy failure projection for terminal deploy=%s status=%s.",
                    deploy_item.pk,
                    final_status,
                )
            raise translated from exc

    def _process_deployment(
        self, deploy_item: Deploy, container_name: str,
        state_tracker: DjangoDeploymentState,
        *,
        task_id: str | None = None,
        activation_callback=None,
        force_rebuild: bool = False,
        deployment_lock=None,
    ):
        return self._deployment_pipeline()._process_deployment(
            deploy_item=deploy_item,
            container_name=container_name,
            state_tracker=state_tracker,
            task_id=task_id,
            activation_callback=activation_callback,
            force_rebuild=force_rebuild,
            deployment_lock=deployment_lock,
        )

    def _execute_swarm_deployment(
        self, deploy_item: Deploy, container_name: str, platform: str,
        dockerfile_text: str, state_tracker: DjangoDeploymentState,
        *, cfg: dict, activation_callback=None, task_id: str | None = None,
        deployment_lock=None,
    ):
        return self._deployment_pipeline()._execute_swarm_deployment(
            deploy_item=deploy_item,
            container_name=container_name,
            platform=platform,
            dockerfile_text=dockerfile_text,
            state_tracker=state_tracker,
            cfg=cfg,
            activation_callback=activation_callback,
            task_id=task_id,
            deployment_lock=deployment_lock,
        )

    def _execute_native_swarm_lifecycle(
        self,
        deploy_item,
        container_name: str,
        state_tracker: DjangoDeploymentState,
        *,
        cfg: dict,
        execution_plan,
        deployment_lock=None,
        dockerfile_text: str,
        zip_path: str,
        platform: str,
        resource_limits: dict,
        build_resource_policy: dict,
        build_options: dict,
        runtime_options: dict,
        networks: list[tuple[str, str]],
        volume_specs: list[VolumeSpec],
        endpoint_specs: list[EndpointSpec],
        environment: dict[str, str],
        port: int | None,
        server_type,
        celery: bool,
        celery_beat: bool,
        entry_point,
        worker_count: int,
        runtime_version,
        package_manager,
        working_directory: str,
        build_dir,
        install_command,
        build_command,
        start_command,
        frontend: dict,
        document_root,
        static_dir,
        media_dir,
        url_handling: dict,
        healthcheck_path,
        healthcheck_expected_status,
        healthcheck_timeout: float,
    ):
        return self._deployment_pipeline()._execute_native_swarm_lifecycle(
            deploy_item=deploy_item,
            container_name=container_name,
            state_tracker=state_tracker,
            cfg=cfg,
            execution_plan=execution_plan,
            deployment_lock=deployment_lock,
            dockerfile_text=dockerfile_text,
            zip_path=zip_path,
            platform=platform,
            resource_limits=resource_limits,
            build_resource_policy=build_resource_policy,
            build_options=build_options,
            runtime_options=runtime_options,
            networks=networks,
            volume_specs=volume_specs,
            endpoint_specs=endpoint_specs,
            environment=environment,
            port=port,
            server_type=server_type,
            celery=celery,
            celery_beat=celery_beat,
            entry_point=entry_point,
            worker_count=worker_count,
            runtime_version=runtime_version,
            package_manager=package_manager,
            working_directory=working_directory,
            build_dir=build_dir,
            install_command=install_command,
            build_command=build_command,
            start_command=start_command,
            frontend=frontend,
            document_root=document_root,
            static_dir=static_dir,
            media_dir=media_dir,
            url_handling=url_handling,
            healthcheck_path=healthcheck_path,
            healthcheck_expected_status=healthcheck_expected_status,
            healthcheck_timeout=healthcheck_timeout,
        )

    @staticmethod
    def _compile_native_plan(
        *,
        deploy_item: Deploy,
        service,
        container_name: str,
        runtime_graph: ServiceRuntimeGraph | None,
        environment: dict[str, str],
        runtime_options: dict,
        resource_limits: dict,
        networks: list[tuple[str, str]],
        volume_specs: list[VolumeSpec],
        endpoint_specs: list[EndpointSpec],
        healthcheck_path,
        healthcheck_expected_status,
        healthcheck_timeout,
    ):
        return DeploymentExecutionPipeline._compile_native_plan(
            deploy_item=deploy_item,
            service=service,
            container_name=container_name,
            runtime_graph=runtime_graph,
            environment=environment,
            runtime_options=runtime_options,
            resource_limits=resource_limits,
            networks=networks,
            volume_specs=volume_specs,
            endpoint_specs=endpoint_specs,
            healthcheck_path=healthcheck_path,
            healthcheck_expected_status=healthcheck_expected_status,
            healthcheck_timeout=healthcheck_timeout,
        )

    # ------------------------------------------------------------------
    # Volume resolution (unchanged)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_volumes_for_service(service):
        return DeploymentExecutionPipeline._get_volumes_for_service(
            service=service,
        )

    # Laravel/PHP writable paths that must be volumes when root FS is RO.
    _LARAVEL_DEFAULT_VOLUMES = (
        ("storage", "/var/www/html/storage", 512),
        ("bootstrap-cache", "/var/www/html/bootstrap/cache", 128),
    )
    _LARAVEL_SQLITE_VOLUME = ("database", "/var/www/html/database", 256)

    @classmethod
    def _ensure_laravel_volumes(
        cls, service, platform: str, *, db_connection: str | None = None
    ) -> None:
        return DeploymentExecutionPipeline._ensure_laravel_volumes(
            service=service,
            platform=platform,
            db_connection=db_connection,
        )


    @classmethod
    def _ensure_docker_source_volumes(cls, service, volume_defs: list[dict]) -> None:
        return DeploymentExecutionPipeline._ensure_docker_source_volumes(
            service=service,
            volume_defs=volume_defs,
        )

    @staticmethod
    def _volume_specs(deploy_item: Deploy, platform: str | None = None) -> list:
        return DeploymentExecutionPipeline._volume_specs(
            deploy_item=deploy_item,
            platform=platform,
        )
