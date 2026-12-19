"""
deployments/core/orchestrator.py
--------------------------------
Swarm-only deployment pipeline:
  * Docker builds produce immutable images; all runtime execution is applied
    as Swarm services and tasks.
  * Swarm update and rollback policies own task replacement. No standalone
    containers are started, renamed, or reconciled by this orchestrator.
  * Cancellation and failure recovery operate only on Swarm mutation journals.
  * Legacy standalone containers are removed only by separately scoped,
    ownership-checked migration cleanup.
"""

from __future__ import annotations

import shutil
from typing import Optional

from .cleanup import CleanupManager
from .converter import convert_zip_to_tar
from .deployment_logger import DeploymentLogger
from .dockerfile import DockerfileGenerator
from deployments.common.exceptions import (
    DeploymentCancelled,
    DeploymentError,
    StaleDeploymentWorkerError,
    to_deployment_error,
)
import docker

from .manager.image_manager import Image
from .platform_bridge import enrich_config_from_project, extract_zip_to_temp
from .types import DeploymentConfig, DeploymentResult, EventSink
from .validation import DeploymentValidator
from .volumes import VolumeMountManager
from .swarm import SwarmRuntime
from deployments.planning.runtime_spec import RuntimeSpec
from deployments.common.deadline import DeploymentDeadline


class DeploymentOrchestrator:
    def __init__(
        self,
        *,
        event_sink: EventSink = None,
        deployment_id: Optional[str] = None,
        cancel_check: Optional[callable] = None,
        ownership_check: Optional[callable] = None,
        activation_callback: Optional[callable] = None,
        swarm_runtime: SwarmRuntime | None = None,
        deadline: DeploymentDeadline | None = None,
    ):
        """
        Parameters
        ----------
        event_sink
            Callable that receives ``DeploymentEvent`` instances for
            streaming logs / progress.
        deployment_id
            Correlation ID included in every log record.
        cancel_check
            Optional zero-arg callable returning True if the deployment
            has been cancelled.  Checked between stages.
        """
        self.logger = DeploymentLogger(deployment_id=deployment_id, sink=event_sink)
        self.validator = DeploymentValidator()
        self.dockerfile_generator = DockerfileGenerator()
        self.volume_manager = VolumeMountManager(logger=self.logger)
        self.cleanup_manager = CleanupManager(logger=self.logger)
        self._cancel_check = cancel_check
        self._ownership_check = ownership_check
        self._activation_callback = activation_callback
        self._swarm_runtime_instance = swarm_runtime
        self._deadline = deadline
        self._base_image_refs: list[str] = []
        self._swarm_recovery_context: dict = {}

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def deploy(self, config: DeploymentConfig) -> DeploymentResult:
        """Build an immutable image and apply it exclusively as Swarm services."""
        image_built = False
        inspect_temp_dir = None
        stale_worker = False

        if self._deadline and self._deadline.expired():
            raise DeploymentError(
                "The deployment lifecycle deadline has expired before execution could continue.",
                stage="timeout",
                code="DEPLOYMENT_DEADLINE_EXCEEDED",
                recoverable=False,
            )

        self.logger.info(
            "deployment_started",
            "Swarm deployment started.",
            progress=1,
            details={"service": config.name, "image": config.image_ref},
        )

        try:
            self._check_cancelled()
            self.logger.info("validation", "Validating deployment configuration.", progress=5)
            self.validator.validate(config)

            self._check_cancelled()
            self.logger.info("prepare_resources", "Preparing build context.", progress=10)
            tar_stream = convert_zip_to_tar(config.zip_path)

            try:
                inspect_temp_dir, project_root = extract_zip_to_temp(config.zip_path)
                config = enrich_config_from_project(
                    config,
                    project_root,
                    logger_sink=self.logger,
                )
            except DeploymentError:
                raise
            except Exception as exc:
                raise to_deployment_error(exc, stage="platform_detection") from exc

            self._check_cancelled()
            from deploy.base_images import ensure_base_images

            resolved_bases = ensure_base_images(
                config,
                build_policy=config.build_resource_policy,
                logger_sink=self.logger,
                deployment_id=self.logger.deployment_id,
                cancel_check=self._cancel_check,
                ownership_check=self._ownership_check,
            )
            if resolved_bases:
                from dataclasses import replace as dataclass_replace

                config = dataclass_replace(config, base_images=resolved_bases)
                self._base_image_refs = list(resolved_bases.values())
                self.logger.info(
                    "base_image",
                    "Resolved base runtime image cache.",
                    progress=19,
                    details={"base_images": resolved_bases},
                )

            from deploy.base_images import mark_application_phase_started

            mark_application_phase_started(self.logger.deployment_id)
            self._check_cancelled()

            dockerfile_text = self.dockerfile_generator.render(
                platform=config.platform,
                dockerfile_template=config.dockerfile_template,
                tar_stream=tar_stream,
                config=config,
                logger=self.logger,
            )

            self.logger.info("image_build", "Building immutable application image.", progress=20)
            from deploy.build_cache import get_build_cache_sources

            cache_sources = get_build_cache_sources(self.logger.deployment_id)
            image = Image(
                config.name,
                str(config.tag),
                dockerfile_text,
                tar_stream,
                max_cpu=config.resource_limits.get("cpu", config.max_cpu),
                max_ram=config.resource_limits.get("memory_mb", config.max_ram),
                build_options=config.build_options,
                build_resource_policy=config.build_resource_policy,
                deployment_id=self.logger.deployment_id,
                cache_sources=cache_sources,
                build_labels={
                    "io.passdeployer.deployment": str(self.logger.deployment_id or ""),
                    "io.passdeployer.service": str((config.labels or {}).get("service.id") or ""),
                    **(
                        {"passdeployer.test_run": str(config.labels["passdeployer.test_run"])}
                        if config.labels.get("passdeployer.test_run")
                        else {}
                    ),
                },
            )
            built_image = image.create(
                on_build_output=self._on_build_output,
                cancel_check=self._cancel_check,
                ownership_check=self._ownership_check,
                timeout_seconds=self._deadline.remaining() if self._deadline else None,
            )
            image_built = True
            self._persist_runtime_provenance(config, built_image)

            try:
                from deploy.build_cache import (
                    record_application_image,
                    enforce_service_cache_quota,
                    enforce_user_cache_quota,
                )

                artifact = record_application_image(self.logger.deployment_id, built_image)
                enforce_service_cache_quota(str(artifact.service_id))
                enforce_user_cache_quota(str(artifact.user_id))
            except Exception:
                self.logger.warning(
                    "image_build",
                    "Application build-cache accounting could not be completed.",
                    progress=35,
                    details={"deployment_id": self.logger.deployment_id},
                )

            self.logger.info(
                "image_build",
                "Application image built successfully.",
                progress=35,
                details={"image": config.image_ref},
            )

            self._check_cancelled()
            self._ensure_networks(config)
            self.logger.info("volume_creation", "Preparing registered persistent volumes.", progress=40)
            service_id = str((config.labels or {}).get("service.id") or "").strip() or None
            if any(
                str(getattr(volume, "mount_type", "volume") or "volume").lower() == "volume"
                for volume in (config.volumes or [])
            ) and not service_id:
                raise DeploymentError(
                    "Persistent volume mounts require an owning Service.",
                    stage="volume_creation",
                    code="VOLUME_OWNER_REQUIRED",
                    user_message="This deployment cannot use unregistered persistent storage.",
                    details={"capacity_mode": "LOGICAL_ONLY"},
                )

            effective_volumes = self.volume_manager.ensure_default_volumes(
                list(config.volumes or []),
                platform=getattr(config, "platform", None) or getattr(config, "platform_type", None),
                service_name=getattr(config, "name", None),
                size_mb=None,
                service_id=service_id,
            )
            self.volume_manager.prepare(
                effective_volumes,
                service_id=service_id,
                application_id=str((config.labels or {}).get("application.id") or "") or None,
                deployment_id=str((config.labels or {}).get("deployment.id") or "") or None,
                test_run_id=str((config.labels or {}).get("passdeployer.test_run") or "") or None,
            )
            from dataclasses import replace as dataclass_replace

            config = dataclass_replace(config, volumes=effective_volumes)
            self.volume_manager.warn_about_usage(effective_volumes)
            self.logger.info(
                "volume_creation",
                "Registered Swarm volume mounts are ready.",
                progress=48,
                details={"volume_count": len(effective_volumes)},
            )

            self._check_cancelled()
            return self._deploy_swarm_runtime(config, image_ref=config.image_ref)

        except StaleDeploymentWorkerError as exc:
            stale_worker = True
            return DeploymentResult(
                success=False,
                status="stale",
                message="Deployment worker lost lifecycle ownership; runtime state was left for its current owner.",
                image_ref=config.image_ref,
                container_name=config.name,
                error=str(exc),
                stage="stale_worker",
                details={"worker_ownership_lost": True},
            )
        except DeploymentCancelled as exc:
            return self._handle_cancellation(config, exc, image_built=image_built)
        except DeploymentError as exc:
            return self._handle_failure(config, exc, image_built=image_built)
        except Exception as exc:
            wrapped = to_deployment_error(exc, stage="deployment")
            return self._handle_failure(config, wrapped, image_built=image_built)
        finally:
            try:
                from deploy.base_images import base_image_settings, release_base_image_leases

                if not stale_worker:
                    release_base_image_leases(
                        self.logger.deployment_id,
                        remove_if_unretained=not base_image_settings()["retain_after_deploy"],
                    )
            except Exception as exc:
                self.logger.warning(
                    "cleanup",
                    f"Failed to release base image leases: {exc}",
                    progress=99,
                )
            if inspect_temp_dir:
                shutil.rmtree(inspect_temp_dir, ignore_errors=True)

    def _deploy_swarm_runtime(self, config: DeploymentConfig, *, image_ref: str) -> DeploymentResult:
        """Build the real runtime from Docker Swarm services.

        The image is the only artifact produced by the Dockerfile build. All
        process lifecycle, networking, restart and rollout behavior is owned
        by Swarm services.
        """
        self.logger.info(
            "swarm_validation",
            "Validating Docker Swarm runtime.",
            progress=40,
            details={"service": config.name},
        )
        runtime = self._swarm_runtime()
        try:
            states = runtime.apply_processes(config, image_ref=image_ref)
            self._swarm_recovery_context = dict(runtime._last_apply_recovery or {})
        except Exception as exc:
            self._swarm_recovery_context = dict(
                (getattr(exc, "details", {}) or {}).get("swarm_recovery")
                or getattr(runtime, "_last_apply_recovery", {})
                or {}
            )
            raise
        self._check_cancelled()

        # apply_processes creates/updates every process service concurrently with
        # wait_for_ready=False so multi-process applications can start together.
        # The orchestrator owns the readiness barrier: never journal resources,
        # remove stale/legacy runtimes, activate a revision, or report success
        # until every requested Swarm service has converged to its desired
        # replica count and any configured Docker healthcheck is healthy.
        startup_timeout = max(
            180.0,
            float(getattr(config, "start_timeout", 45) or 45),
            float(getattr(config, "health_timeout", 60) or 60),
        )
        ready_states = {}
        for process_name, applied_state in states.items():
            self._check_cancelled()
            ready_states[process_name] = runtime.wait_ready(
                applied_state.name,
                timeout=startup_timeout,
                expected_image=(
                    getattr(applied_state, "service_image", None)
                    or image_ref
                ),
                cancel_check=self._cancel_check,
            )
        states = ready_states
        self._check_cancelled()

        self.logger.info(
            "swarm_startup",
            "All requested Swarm services reached their desired replica count and healthcheck readiness.",
            progress=88,
            details={
                "services": {
                    key: {
                        "service_id": state.service_id,
                        "replicas_desired": state.replicas_desired,
                        "replicas_running": state.replicas_running,
                        "tasks": [task.__dict__ for task in state.tasks],
                    }
                    for key, state in states.items()
                }
            },
        )

        for key, state in states.items():
            self._journal_resource(
                config,
                kind="swarm_service",
                name=state.name,
                runtime_id=state.service_id,
                state="ready",
            )

        cleanup_failures = []
        service_id = str(config.labels.get("service.id") or "").strip()
        desired_service_names = [state.name for state in states.values()]
        stale_names = list(
            (self._swarm_recovery_context or {}).get("stale_service_names") or []
        )
        if service_id and stale_names:
            stale_removed, stale_failures = runtime.cleanup_stale_process_services(
                service_id=service_id,
                desired_service_names=desired_service_names,
            )
            cleanup_failures.extend(
                {**item, "severity": "critical"} for item in stale_failures
            )
            self.logger.info(
                "cleanup",
                "Stale Swarm process cleanup completed before activation.",
                progress=92,
                details={
                    "removed_stale_services": stale_removed,
                    "stale_cleanup_failures": stale_failures,
                },
            )

        try:
            removed = runtime.cleanup_legacy_containers(
                service_id=str(config.labels.get("service.id") or "")
            )
        except Exception as exc:
            removed = []
            cleanup_failures.append(
                {"resource": "legacy_containers", "severity": "critical", "reason": str(exc)}
            )
        self.logger.info(
            "cleanup",
            "Legacy container runtime cleanup completed.",
            progress=98,
            details={"removed_containers": removed},
        )
        if any(item.get("severity") == "critical" for item in cleanup_failures):
            raise DeploymentError(
                "Required Swarm cleanup could not be completed.",
                stage="cleanup",
                code="DEPLOYMENT_CRITICAL_CLEANUP_FAILED",
                user_message="Required Swarm resource cleanup failed; the deployment was not activated.",
                details={
                    "cleanup_failures": cleanup_failures,
                    "reconciliation_required": True,
                },
            )

        if self._activation_callback is not None:
            self.logger.info(
                "activation",
                "Swarm runtime is ready and required cleanup is complete; committing active revision.",
                progress=94,
                details={"service": config.name, "deployment_id": self.logger.deployment_id},
            )
            self._activation_callback()
        self.logger.info(
            "deployment_completed",
            "Deployment completed successfully on Docker Swarm.",
            progress=100,
            details={
                "runtime": "docker-swarm",
                "image": image_ref,
                "services": sorted(states.keys()),
            },
        )
        primary = states.get("web") or next(iter(states.values()))
        return DeploymentResult(
            success=True,
            status="succeeded",
            message="Deployment completed successfully on Docker Swarm.",
            image_ref=image_ref,
            container_name=config.name,
            details={
                "runtime": "docker-swarm",
                "swarm_service": config.name,
                "services": sorted(states.keys()),
                "replicas": {name: state.replicas_running for name, state in states.items()},
                "primary_task": primary.tasks[0].task_id if primary.tasks else None,
                "removed_legacy_containers": removed,
            },
        )

    # ------------------------------------------------------------------
    # Cancellation
    # ------------------------------------------------------------------

    def _check_cancelled(self) -> None:
        if self._ownership_check is not None:
            self._ownership_check()
        if self._cancel_check is None:
            return
        try:
            result = self._cancel_check()
            if result:
                timeout = result == "timeout"
                raise DeploymentCancelled(
                    "Deployment timed out while work was still running." if timeout else "Deployment cancelled by user request.",
                    stage="timeout" if timeout else "cancelled",
                    code="DEPLOYMENT_TIMEOUT" if timeout else "DEPLOYMENT_CANCELLED",
                    user_message=(
                        "The deployment exceeded its maximum allowed time and was stopped."
                        if timeout else "Deployment cancelled by user request."
                    ),
                    details={"timeout": timeout},
                )
        except DeploymentCancelled:
            raise
        except StaleDeploymentWorkerError:
            raise
        except Exception:
            return

    # ------------------------------------------------------------------
    # Failure / cancellation handlers
    # ------------------------------------------------------------------

    def _recover_swarm_mutations(
        self,
        recovery: dict | None,
        *,
        rollback_progress: int = 96,
    ) -> tuple[bool, bool]:
        """Rollback pre-existing Swarm services and remove newly-created ones."""
        recovery = dict(recovery or {})
        rollback_services = list(recovery.get("rollback_services") or [])
        remove_services = list(recovery.get("remove_services") or [])
        if not rollback_services and not remove_services:
            return False, False

        try:
            runtime = self._swarm_runtime()
        except Exception as exc:
            self.logger.error(
                "rollback",
                f"Unable to initialize Swarm runtime for recovery: {exc}",
                progress=99,
                details={"error": str(exc)},
            )
            return False, True

        rollback_performed = False
        rollback_failed = False

        for service_name in rollback_services:
            try:
                requested = runtime.rollback_service(service_name)
                self.logger.warning(
                    "rollback",
                    (
                        "Swarm service rollback requested."
                        if requested
                        else "Swarm service rollback was already in progress or completed."
                    ),
                    progress=rollback_progress,
                    details={"service": service_name},
                )
                rollback_performed = True
            except docker.errors.NotFound:
                self.logger.info(
                    "rollback",
                    "Swarm service was already absent; no rollback was required.",
                    progress=rollback_progress,
                    details={"service": service_name},
                )
            except Exception as rollback_exc:
                rollback_failed = True
                self.logger.error(
                    "rollback",
                    f"Swarm service rollback failed: {rollback_exc}",
                    progress=99,
                    details={"service": service_name, "error": str(rollback_exc)},
                )

        for service_name in remove_services:
            try:
                runtime.remove(service_name)
                self.logger.warning(
                    "rollback",
                    "Removed newly created failed Swarm process service.",
                    progress=min(99, rollback_progress + 1),
                    details={"service": service_name},
                )
            except Exception as remove_exc:
                rollback_failed = True
                self.logger.error(
                    "rollback",
                    f"Failed to remove newly created Swarm process service: {remove_exc}",
                    progress=99,
                    details={"service": service_name, "error": str(remove_exc)},
                )

        return rollback_performed, rollback_failed

    def _handle_cancellation(
        self,
        config: DeploymentConfig,
        exc: DeploymentCancelled,
        *,
        image_built: bool,
    ) -> DeploymentResult:
        rollback_performed, rollback_failed = self._recover_swarm_mutations(
            (exc.details or {}).get("swarm_recovery") or self._swarm_recovery_context,
            rollback_progress=96,
        )
        if image_built:
            try:
                self.cleanup_manager.remove_failed_image(config)
            except Exception as cleanup_exc:
                self.logger.warning(
                    "cleanup",
                    "Failed to remove cancelled deployment image.",
                    progress=99,
                    details={"error": str(cleanup_exc)},
                )

        return DeploymentResult(
            success=False,
            status="cancelled",
            message=exc.user_message,
            image_ref=config.image_ref,
            container_name=config.name,
            rollback_performed=rollback_performed,
            rollback_failed=rollback_failed,
            error=exc.technical_message,
            stage=exc.stage or "cancelled",
            details={
                "error_code": exc.code,
                "error_category": exc.category,
                "user_message": exc.user_message,
                "technical_message": exc.technical_message,
                "rollback_performed": rollback_performed,
                "rollback_failed": rollback_failed,
                **(exc.details or {}),
            },
        )

    def _handle_failure(
        self,
        config: DeploymentConfig,
        exc: DeploymentError,
        *,
        image_built: bool,
    ) -> DeploymentResult:
        recovery = dict(
            (exc.details or {}).get("swarm_recovery")
            or self._swarm_recovery_context
            or {}
        )
        rollback_performed = False
        rollback_failed = False
        if recovery:
            rollback_performed, rollback_failed = self._recover_swarm_mutations(
                recovery,
                rollback_progress=96,
            )
        else:
            self.logger.warning(
                "rollback",
                "No Swarm mutation context was recorded; existing services were left untouched.",
                progress=96,
                details={"service": config.name},
            )

        underlying_error = (exc.details or {}).get("error")
        if not underlying_error and exc.technical_message != exc.user_message:
            underlying_error = exc.technical_message
        error_type = (exc.details or {}).get("error_type")
        status_code = (exc.details or {}).get("status_code")
        if underlying_error and underlying_error not in exc.message:
            detailed_message = (
                f"{exc.message} Underlying error: {error_type or 'error'}: {underlying_error}"
            )
            if status_code is not None:
                detailed_message += f" (HTTP {status_code})"
        else:
            detailed_message = exc.message

        self.logger.logger.error(
            "deploy=%s stage=%s code=%s category=%s recoverable=%s: %s",
            self.logger.deployment_id,
            exc.stage,
            exc.code,
            exc.category,
            exc.recoverable,
            detailed_message,
            exc_info=True,
        )

        if image_built:
            try:
                self.cleanup_manager.remove_failed_image(config)
            except Exception as cleanup_exc:
                self.logger.warning(
                    "cleanup",
                    "Failed to remove unsuccessful deployment image.",
                    progress=99,
                    details={"error": str(cleanup_exc), "image": config.image_ref},
                )
        try:
            self.cleanup_manager.prune_dangling_images()
        except Exception as cleanup_exc:
            self.logger.warning(
                "cleanup",
                f"Failed to prune dangling images: {cleanup_exc}",
                progress=99,
            )

        diagnostic_keys = (
            "registry_error",
            "registry_error_code",
            "registry_error_retryable",
            "registry_error_retry_reason",
            "build_error_message",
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
            "stage",
        )
        build_diagnostics = {
            key: (exc.details or {})[key]
            for key in diagnostic_keys
            if key in (exc.details or {})
        }
        self.logger.error(
            "deployment_failed",
            exc.user_message,
            progress=100,
            details={
                "stage": exc.stage,
                "error_code": exc.code,
                "error_category": exc.category,
                "recoverable": exc.recoverable,
                "user_message": exc.user_message,
                "technical_message": exc.technical_message,
                "rollback_performed": rollback_performed,
                "rollback_failed": rollback_failed,
                "error": underlying_error or "",
                "error_type": error_type or "",
                "reason_code": str((exc.details or {}).get("reason_code") or ""),
                "http_status": status_code,
                "docker_api_reached": (exc.details or {}).get("docker_api_reached"),
                "docker_runtime": (exc.details or {}).get("docker_runtime"),
                **build_diagnostics,
            },
        )
        return DeploymentResult(
            success=False,
            status="failed",
            message=exc.user_message,
            image_ref=config.image_ref,
            container_name=config.name,
            rollback_performed=rollback_performed,
            rollback_failed=rollback_failed,
            error=exc.technical_message,
            stage=exc.stage,
            details={
                **(exc.details or {}),
                "error_code": exc.code,
                "error_category": exc.category,
                "recoverable": exc.recoverable,
                "user_message": exc.user_message,
                "technical_message": exc.technical_message,
                "rollback_performed": rollback_performed,
                "rollback_failed": rollback_failed,
            },
        )

    def _journal_resource(self, config: DeploymentConfig, *, kind: str, name: str, state: str, runtime_id: str = "", error: str = "") -> None:
        """Persist deployment ownership of a runtime resource best-effort."""
        deployment_id = str(self.logger.deployment_id or "").strip()
        if not deployment_id or not name:
            return
        try:
            from deploy.models import DeploymentResource
            DeploymentResource.objects.update_or_create(
                deployment_id=deployment_id,
                kind=str(kind)[:64],
                name=str(name)[:255],
                defaults={
                    "runtime_id": str(runtime_id or "")[:255],
                    "state": str(state)[:32],
                    "owned": True,
                    "last_error": str(error or "")[:4000],
                },
            )
        except Exception as exc:
            self.logger.warning(
                "resource_journal",
                "Failed to persist deployment resource journal entry.",
                details={"kind": kind, "name": name, "state": state, "error": str(exc)},
            )

    def _swarm_runtime(self) -> SwarmRuntime:
        runtime = getattr(self, "_swarm_runtime_instance", None)
        if runtime is None:
            runtime = SwarmRuntime()
            self._swarm_runtime_instance = runtime
        return runtime

    def _ensure_networks(self, config: DeploymentConfig):
        self.logger.info("network_creation", "Ensuring Swarm overlay networks exist.", progress=36)
        runtime = self._swarm_runtime()
        runtime.assert_active()
        specs = list(config.networks or [])
        has_public_http = any(
            bool(getattr(endpoint, "enabled", True))
            and str(getattr(endpoint, "exposure", "") or "").lower() == "public"
            and str(getattr(endpoint, "protocol", "") or "").lower() in {"http", "https", "ws"}
            for endpoint in (config.endpoints or [])
        )
        if has_public_http and all(str(getattr(spec, "name", "")) != "proxy_net" for spec in specs):
            specs.append(type("NetworkSpec", (), {"name": "proxy_net", "attachable": True, "internal": False})())

        for spec in specs:
            runtime.ensure_network(
                str(spec.name),
                attachable=bool(getattr(spec, "attachable", True)),
                internal=bool(getattr(spec, "internal", False)),
            )
            self.logger.info(
                "network_creation",
                f"Swarm overlay network '{spec.name}' is ready.",
                progress=38,
                details={"network": spec.name, "internal": bool(getattr(spec, "internal", False))},
            )

    def _persist_runtime_provenance(self, config: DeploymentConfig, built_image) -> None:
        """Persist release identity and the immutable runtime specification."""
        deployment_id = str(self.logger.deployment_id or "").strip()
        if not deployment_id:
            return
        try:
            attrs = getattr(built_image, "attrs", {}) or {}
            repo_digests = list(attrs.get("RepoDigests") or ())
            digest = ""
            if repo_digests:
                digest = str(repo_digests[0]).split("@", 1)[-1]
            if not digest:
                digest = str(getattr(built_image, "id", "") or "")
            revision_id = str((config.labels or {}).get("revision.id") or "")
            source_revision = str((config.labels or {}).get("source.revision") or revision_id)
            runtime_spec = RuntimeSpec.from_config(
                config,
                image_ref=str(config.image_ref),
                image_digest=digest,
                source_revision=source_revision,
                revision_id=revision_id,
            )
            from deploy.models import Deploy
            Deploy.objects.filter(pk=deployment_id).update(
                image_ref=str(config.image_ref or ""),
                image_digest=digest,
                source_revision=source_revision,
                runtime_revision_id=revision_id,
                runtime_spec=runtime_spec.as_dict(),
                runtime_spec_sha256=runtime_spec.sha256,
            )
        except Exception as exc:
            # Provenance is required for exact rollback where supported, so a
            # persistence failure is surfaced instead of silently claiming the
            # runtime has durable immutable identity.
            raise DeploymentError(
                "Deployment provenance could not be persisted.",
                stage="provenance",
                code="DEPLOYMENT_PROVENANCE_PERSIST_FAILED",
                user_message="The deployment could not persist its immutable runtime identity.",
                details={"error": str(exc), "error_type": type(exc).__name__},
            ) from exc

    def _on_build_output(self, chunk):
        """Forward docker build stream to DeploymentLogger."""
        if "stream" in chunk:
            message = (chunk.get("stream") or "").strip()
            if not message:
                return
            lower = message.lower()
            if any(
                k in lower
                for k in (
                    "successfully built", "successfully tagged", "writing image",
                    "error", "failed",
                )
            ):
                self.logger.info("image_build", message, progress=30)
            else:
                self.logger.info("image_build", message, progress=25)
        elif "status" in chunk:
            status = chunk.get("status")
            progress = chunk.get("progress")
            message = f"{status} {progress}".strip() if progress else status
            self.logger.info(
                "image_build", message, progress=25,
                details={"docker_status": status},
            )
        elif "error" in chunk or "errorDetail" in chunk:
            detail = chunk.get("errorDetail")
            detail = detail if isinstance(detail, dict) else {}
            message = (
                chunk.get("error")
                or detail.get("message")
                or detail.get("detail")
                or "Docker build error"
            )
            self.logger.error(
                "image_build",
                str(message)[:2000],
                progress=25,
                details={"docker_build_error": chunk},
            )
