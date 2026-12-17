"""
deployments/core/orchestrator.py
--------------------------------
Deployment orchestrator — the pipeline that takes a DeploymentConfig
end-to-end from validation to a running Docker Swarm Service/Task.

Key changes vs. legacy:
  * The legacy container snapshot path is used only when Swarm is disabled. When Swarm is enabled,
    the Swarm Service is the runtime state and its update/rollback policy owns task replacement.
  * Container replacement uses the rename-old strategy: rename the old
    container out of the way, create + start the new one, then remove
    the old.  This eliminates the stop-old → create-new downtime window
    AND means rollback can simply rename the old container back if
    create/start fails.
  * Rollback failures are NO LONGER SWALLOWED.  The DeploymentResult
    carries ``rollback_performed`` and ``rollback_failed`` so the caller
    can mark the deploy appropriately.
  * Mid-deployment cancellation is now supported via cancellation
    tokens checked between stages.
  * ``prune_dangling_images`` failures are logged but do not mask the
    deploy result.
"""

from __future__ import annotations

import shutil
import re
from typing import Optional

from .cleanup import CleanupManager
from .converter import convert_zip_to_tar
from .deployment_logger import DeploymentLogger
from .dockerfile import DockerfileGenerator
from deployments.common.exceptions import (
    DeploymentCancelled,
    DeploymentError,
    RollbackError,
    StaleDeploymentWorkerError,
    to_deployment_error,
)
import docker

from .health import DockerHealthChecker
from .manager.container_manager import Container
from deployments.common.docker_identity import canonical_process_name
from .manager.image_manager import Image
from .manager.network_manager import Network
from .platform_bridge import enrich_config_from_project, extract_zip_to_temp
from .rollback import ContainerSnapshot, RollbackManager
from .types import DeploymentConfig, DeploymentResult, EventSink, EndpointSpec
from .routing import public_http_endpoints, resolve_public_host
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
        runtime_backend: str = "legacy_docker",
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
        self.health_checker = DockerHealthChecker(logger=self.logger)
        self.rollback_manager = RollbackManager(logger=self.logger)
        self.cleanup_manager = CleanupManager(logger=self.logger)
        self._cancel_check = cancel_check
        self._ownership_check = ownership_check
        self._activation_callback = activation_callback
        self._runtime_backend = str(runtime_backend or "legacy_docker").strip().lower()
        self._swarm_runtime_instance = swarm_runtime
        self._deadline = deadline
        self._created_process_containers: list[Container] = []
        self._base_image_refs: list[str] = []
        self._swarm_recovery_context: dict = {}

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def deploy(self, config: DeploymentConfig) -> DeploymentResult:
        snapshot: ContainerSnapshot = ContainerSnapshot.empty(config.name)
        image_built = False
        volume_binds: dict = {}
        inspect_temp_dir = None
        new_container_started = False
        renamed_old_name: str | None = None
        stale_worker = False
        self._created_process_containers = []
        if self._deadline and self._deadline.expired():
            raise DeploymentError(
                "The deployment lifecycle deadline has expired before execution could continue.",
                stage="timeout",
                code="DEPLOYMENT_DEADLINE_EXCEEDED",
                recoverable=False,
            )

        self.logger.info(
            "deployment_started",
            "Deployment started.",
            progress=1,
            details={"container": config.name, "image": config.image_ref},
        )

        try:
            self._check_cancelled()

            # 1. Validate
            self.logger.info("validation", "Validating deployment configuration.", progress=5)
            self.validator.validate(config)

            self._check_cancelled()

            # 2. Build context (zip -> tar)
            self.logger.info("prepare_resources", "Preparing build context.", progress=10)
            tar_stream = convert_zip_to_tar(config.zip_path)

            # 3. Platform auto-detection
            try:
                inspect_temp_dir, project_root = extract_zip_to_temp(config.zip_path)
                config = enrich_config_from_project(
                    config, project_root, logger_sink=self.logger,
                )
            except DeploymentError:
                raise
            except Exception as exc:
                raise to_deployment_error(exc, stage="platform_detection") from exc

            self._check_cancelled()

            # 4. Resolve operator-owned base runtime images before rendering.
            # Existing images are reused; missing/invalid images are built once
            # and registered in BaseRuntimeImage.
            try:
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
                    from dataclasses import replace as _replace
                    config = _replace(config, base_images=resolved_bases)
                    self._base_image_refs = list(resolved_bases.values())
                    self.logger.info(
                        "base_image",
                        "Resolved base runtime image cache.",
                        progress=19,
                        details={"base_images": resolved_bases},
                    )
            except Exception:
                # A base-image build failure must fail the deployment with the
                # real reason; silently falling back would destroy predictability.
                raise

            # Base-image resolution has its own clock. Once all required base
            # images are available, start a fresh full application budget.
            from deploy.base_images import mark_application_phase_started
            mark_application_phase_started(self.logger.deployment_id)
            self._check_cancelled()

            # 5. Generate Dockerfile
            dockerfile_text = self.dockerfile_generator.render(
                platform=config.platform,
                dockerfile_template=config.dockerfile_template,
                tar_stream=tar_stream,
                config=config,
                logger=self.logger,
            )

            # 5. Snapshot existing container for rollback (BEFORE any mutation)
            existing_container = Container(config.name)
            if not self._runtime_backend == "swarm" and existing_container.exists():
                snapshot = ContainerSnapshot.capture(existing_container)
                self.logger.info(
                    "state_snapshot",
                    "Captured previous container state for rollback.",
                    progress=18,
                    details={
                        "previous_image_ref": snapshot.image_ref,
                        "network_count": len(snapshot.networks),
                        "env_keys": sorted(snapshot.environment.keys()),
                    },
                )
            else:
                snapshot = ContainerSnapshot.empty(config.name)

            self._check_cancelled()

            # 6. Build image
            self.logger.info("image_build", "Building Docker image.", progress=20)
            from deploy.build_cache import get_build_cache_sources
            cache_sources = get_build_cache_sources(self.logger.deployment_id)
            image = Image(
                config.name, str(config.tag), dockerfile_text, tar_stream,
                max_cpu=config.resource_limits.get("cpu", config.max_cpu),
                max_ram=config.resource_limits.get("memory_mb", config.max_ram),
                build_options=config.build_options,
                build_resource_policy=config.build_resource_policy,
                deployment_id=self.logger.deployment_id,
                cache_sources=cache_sources,
                build_labels={
                    "io.passdeployer.deployment": str(self.logger.deployment_id or ""),
                    "io.passdeployer.service": str((config.labels or {}).get("service.id") or ""),
                    **({"passdeployer.test_run": str(config.labels["passdeployer.test_run"])} if config.labels.get("passdeployer.test_run") else {}),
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
                # Cache accounting is operational telemetry/retention; it must
                # never turn a successfully built application image into a
                # failed deployment.
                self.logger.warning(
                    "image_build",
                    "Application build-cache accounting could not be completed.",
                    progress=35,
                    details={"deployment_id": self.logger.deployment_id},
                )
            self.logger.info(
                "image_build", "Docker image built successfully.",
                progress=35, details={"image": config.image_ref},
            )

            self._check_cancelled()

            # 7. Networks + managed volumes
            # Both classic and Swarm execution use the same registry-backed
            # volume preparation. This prevents Swarm from creating a same-
            # named local volume on a different node without quota accounting.
            self._ensure_networks(config)
            self.logger.info("volume_creation", "Preparing Docker volume mounts.", progress=40)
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
            volume_binds = self.volume_manager.prepare(
                effective_volumes,
                service_id=service_id,
                application_id=str((config.labels or {}).get("application.id") or "") or None,
                deployment_id=str((config.labels or {}).get("deployment.id") or "") or None,
                test_run_id=str((config.labels or {}).get("passdeployer.test_run") or "") or None,
            )
            from dataclasses import replace as _replace
            config = _replace(config, volumes=effective_volumes)
            self.volume_manager.warn_about_usage(effective_volumes)
            self.logger.info(
                "volume_creation",
                "Docker volume mounts are ready.",
                progress=48,
                details={"volume_count": len(effective_volumes)},
            )

            self._check_cancelled()

            if self._runtime_backend == "swarm":
                return self._deploy_swarm_runtime(config, image_ref=config.image_ref)
            # 8. Container replacement — RENAME-OLD strategy
            # Rename the existing container out of the way BEFORE creating
            # the new one.  This:
            #   * Eliminates the stop-old -> create-new downtime window
            #     (the old container stays running until the new one is
            #     ready to take traffic).
            #   * Means rollback on create/start failure is just: stop+
            #     remove the half-built new container, rename the old
            #     one back.  No image rebuild needed.
            public_endpoints = [
                endpoint for endpoint in (config.endpoints or [])
                if endpoint.enabled and endpoint.exposure == "public"
            ]
            primary_public = public_endpoints[0] if public_endpoints else None
            if config.endpoints:
                # EndpointSpec becomes the source of public routing. Do not
                # synthesize a public Traefik route merely because a legacy
                # platform has a default container port.
                effective_entry_port = primary_public.target_port if primary_public else None
                effective_public_host = (
                    primary_public.hostname
                    if primary_public and primary_public.hostname
                    else config.public_host
                )
            else:
                effective_entry_port = config.port
                effective_public_host = config.public_host

            replacement_container = Container(
                config.name,
                config.image_ref,
                config.max_cpu,
                config.max_ram,
                [network.name for network in config.networks],
                volume_binds,
                config.read_only,
                entry_port=effective_entry_port,
                environment=dict(config.environment) if config.environment else {},
                labels={
                    **self._endpoint_labels(config),
                    **{
                        str(k): str(v)
                        for k, v in config.labels.items()
                        if str(k) not in {"managed-by", "deployment.id", "service.id"}
                    },
                    "managed-by": "django-paas-deployer",
                    "deployment.id": str(config.labels.get("deployment.id") or self.logger.deployment_id or ""),
                    "service.id": str(config.labels.get("service.id") or ""),
                },
                exposed_ports=(config.runtime_options or {}).get("exposed_ports") or {},
                port_bindings=(config.runtime_options or {}).get("port_bindings") or {},
                router_name=f"{config.name}-deploy-{self.logger.deployment_id or 'current'}",
                public_host=effective_public_host,
                healthcheck_path=config.healthcheck_path,
                restart_policy=(config.runtime_options or {}).get("restart_policy") or None,
                resource_limits=config.resource_limits,
            )

            self._check_cancelled()
            if existing_container.exists():
                self._assert_rolling_port_compatible(existing_container, config)
                renamed_old_name = f"{config.name}-old-{int(__import__('time').time())}"
                self.logger.info(
                    "container_replacement",
                    f"Renaming existing container to '{renamed_old_name}'.",
                    progress=55,
                )
                existing_container.rename(renamed_old_name)

            self.logger.info(
                "container_creation", "Creating replacement container.", progress=65
            )
            try:
                self._check_cancelled()
                replacement_container.create()
                self._journal_resource(config, kind="container", name=config.name, state="created")
            except DeploymentError:
                # Rollback the rename so the old container resumes traffic.
                if renamed_old_name:
                    self._undo_rename(renamed_old_name, config.name)
                raise

            self.logger.info(
                "container_startup", "Starting replacement container.", progress=80
            )
            try:
                self._check_cancelled()
                replacement_container.start()
                new_container_started = True
                self._journal_resource(config, kind="container", name=config.name, state="started")
            except DeploymentError:
                # New container was created but failed to start.  Remove
                # it, then rename the old one back.
                try:
                    replacement_container.remove()
                except Exception as cleanup_exc:
                    self.logger.warning(
                        "cleanup",
                        f"Failed to remove failed replacement container: {cleanup_exc}",
                        progress=82,
                    )
                if renamed_old_name:
                    self._undo_rename(renamed_old_name, config.name)
                raise

            # 9. Health check
            self.logger.info("health_check", "Verifying container health.", progress=86)
            health = self.health_checker.wait_until_healthy(
                config.name,
                timeout=int(max(1, self._deadline.bound(config.health_timeout) if self._deadline else config.health_timeout)),
                interval=config.health_interval,
                healthcheck_path=config.healthcheck_path,
                expected_status=config.healthcheck_expected_status,
                request_timeout=config.healthcheck_timeout,
                port=config.port,
                cancel_check=self._cancel_check,
            )

            self._journal_resource(config, kind="container", name=config.name, state="ready")

            process_specs = list((config.runtime_options or {}).get("processes") or [])
            if process_specs:
                self._deploy_process_containers(
                    config,
                    process_specs=process_specs,
                    runtime_environment=dict(config.environment or {}),
                    volume_binds=volume_binds,
                )

            cleanup_failures = []
            if renamed_old_name:
                old_cleanup_ok = self._cleanup_old_container(renamed_old_name, config.stop_timeout)
                if old_cleanup_ok:
                    self._journal_resource(config, kind="container", name=renamed_old_name, state="retired")
                else:
                    cleanup_failures.append({
                        "resource": renamed_old_name,
                        "severity": "critical",
                        "reason": "old_container_cleanup_failed",
                    })
            cleanup_failures.extend(self._cleanup_previous_process_containers(config))
            try:
                self.cleanup_manager.prune_dangling_images()
            except Exception as exc:
                self.logger.warning(
                    "cleanup",
                    f"Failed to prune dangling images: {exc}",
                    progress=99,
                    details={
                        "cleanup_severity": "best_effort",
                        "reconciliation_required": True,
                        "error": str(exc),
                    },
                )
            if any(item.get("severity") == "critical" for item in cleanup_failures):
                raise DeploymentError(
                    "Required deployment cleanup could not be completed.",
                    stage="cleanup",
                    code="DEPLOYMENT_CRITICAL_CLEANUP_FAILED",
                    user_message="Required resource cleanup failed; the deployment was not activated.",
                    details={
                        "cleanup_failures": cleanup_failures,
                        "reconciliation_required": True,
                    },
                )

            # Activation boundary: database selection is changed only after
            # the replacement is actually ready. If the activation write fails,
            # raise so the normal rollback path restores the previous resource.
            if self._activation_callback is not None:
                self.logger.info(
                    "activation",
                    "Replacement is ready; committing active deployment.",
                    progress=94,
                    details={"container": config.name, "deployment_id": self.logger.deployment_id},
                )
                self._activation_callback()
                self._journal_resource(config, kind="container", name=config.name, state="active")

            self.logger.info(
                "deployment_completed",
                "Deployment completed successfully.",
                progress=100,
                details={"image": config.image_ref, "health": health},
            )
            return DeploymentResult(
                success=True,
                status="succeeded",
                message="Deployment completed successfully.",
                image_ref=config.image_ref,
                container_name=config.name,
                previous_image_ref=snapshot.image_ref,
                details={
                    "health": health,
                    "networks": [network.name for network in config.networks],
                    "volumes": [volume.target for volume in config.volumes],
                    "cleanup_failures": cleanup_failures,
                    "reconciliation_required": bool(cleanup_failures),
                },
            )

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
            return self._handle_cancellation(
                config, exc,
                snapshot=snapshot,
                image_built=image_built,
                volume_binds=volume_binds,
                new_container_started=new_container_started,
                renamed_old_name=renamed_old_name,
            )
        except DeploymentError as exc:
            return self._handle_failure(
                config, exc,
                snapshot=snapshot,
                image_built=image_built,
                volume_binds=volume_binds,
                new_container_started=new_container_started,
                renamed_old_name=renamed_old_name,
            )
        except Exception as exc:
            wrapped = to_deployment_error(exc, stage="deployment")
            return self._handle_failure(
                config, wrapped,
                snapshot=snapshot,
                image_built=image_built,
                volume_binds=volume_binds,
                new_container_started=new_container_started,
                renamed_old_name=renamed_old_name,
            )
        finally:
            try:
                from deploy.base_images import base_image_settings, release_base_image_leases
                if not stale_worker:
                    release_base_image_leases(
                        self.logger.deployment_id,
                        remove_if_unretained=not base_image_settings()["retain_after_deploy"],
                    )
            except Exception as exc:
                self.logger.warning("cleanup", f"Failed to release base image leases: {exc}", progress=99)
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

        self.logger.info(
            "swarm_startup",
            "All requested Swarm services reached one running task.",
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
        snapshot: ContainerSnapshot,
        image_built: bool,
        volume_binds: dict,
        new_container_started: bool,
        renamed_old_name: str | None = None,
    ) -> DeploymentResult:
        rollback_performed = False
        rollback_failed = False

        if self._runtime_backend == "swarm":
            swarm_performed, swarm_failed = self._recover_swarm_mutations(
                self._swarm_recovery_context,
                rollback_progress=96,
            )
            rollback_performed = rollback_performed or swarm_performed
            rollback_failed = rollback_failed or swarm_failed
            # Swarm failure recovery is authoritative; do not run legacy
            # container snapshot restoration for this runtime.
            snapshot = ContainerSnapshot.empty(config.name)

        # Capture internal logs if a new container was started then cancelled.
        for failure in self._cleanup_created_process_containers(config):
            self.logger.warning(
                "cleanup",
                "Deployment-owned process cleanup failed during recovery.",
                details=failure,
            )

        if new_container_started:
            try:
                from deployments.core.container_logs import capture_logs_for_deploy

                capture_logs_for_deploy(
                    config.name,
                    deploy_id=self.logger.deployment_id,
                    reason=exc.message or "deployment cancelled",
                    service_id=(config.labels or {}).get("service.id"),
                )
            except Exception:
                pass
            try:
                failed = Container(config.name)
                if failed.exists():
                    failed.stop(timeout=config.stop_timeout)
                    failed.remove()
            except Exception as cleanup_exc:
                self.logger.warning(
                    "cleanup",
                    f"Failed to remove cancelled new container: {cleanup_exc}",
                    progress=97,
                )

        # If the new container was started but cancelled mid-health-check,
        # we still try to roll back to the previous image.
        if snapshot.image_ref and not new_container_started:
            # Nothing to undo — old container was never renamed.
            pass
        elif snapshot.image_ref:
            # Clean up the renamed-old container first so the name is free
            # for restore_from_snapshot to use.
            if renamed_old_name:
                self._cleanup_old_container(renamed_old_name, config.stop_timeout)
            try:
                rollback_performed = self.rollback_manager.restore_from_snapshot(
                    snapshot, stop_timeout=config.stop_timeout,
                )
            except RollbackError as rollback_exc:
                rollback_failed = True
                self.logger.error(
                    "rollback",
                    rollback_exc.message,
                    progress=99,
                    details=rollback_exc.details,
                )

        if image_built:
            try:
                self.cleanup_manager.remove_failed_image(config)
            except Exception as cleanup_exc:
                self.logger.warning(
                    "cleanup",
                    f"Failed to remove cancelled-deploy image: {cleanup_exc}",
                    progress=99,
                )

        return DeploymentResult(
            success=False,
            status="cancelled",
            message=exc.user_message,
            image_ref=config.image_ref,
            container_name=config.name,
            previous_image_ref=snapshot.image_ref,
            rollback_performed=rollback_performed,
            rollback_failed=rollback_failed,
            error=exc.technical_message,
            stage=exc.stage or "cancelled",
            details={
                "error_code": exc.code,
                "error_category": exc.category,
                "user_message": exc.user_message,
                "technical_message": exc.technical_message,
                **(exc.details or {}),
            },
        )

    def _handle_failure(
        self,
        config: DeploymentConfig,
        exc: DeploymentError,
        *,
        snapshot: ContainerSnapshot,
        image_built: bool,
        volume_binds: dict,
        new_container_started: bool,
        renamed_old_name: str | None = None,
    ) -> DeploymentResult:
        rollback_performed = False
        rollback_failed = False

        # Build a richer, operator-actionable error message.  The legacy
        # code only surfaced ``exc.message`` (e.g. "Failed to create
        # container 'X'.") which told the operator NOTHING about why.
        # We now include ``details['error']`` (the actual Docker error)
        # and ``details['error_type']`` when present.
        underlying_error = exc.details.get("error") if exc.details else None
        if not underlying_error:
            underlying_error = exc.technical_message if exc.technical_message != exc.user_message else None
        error_type = exc.details.get("error_type") if exc.details else None
        status_code = exc.details.get("status_code") if exc.details else None

        if underlying_error and underlying_error not in exc.message:
            detailed_message = (
                f"{exc.message} "
                f"Underlying error: {error_type or 'error'}: {underlying_error}"
            )
            if status_code is not None:
                detailed_message += f" (HTTP {status_code})"
        else:
            detailed_message = exc.message

        # Keep the detailed failure in the operator log.  The user-facing
        # deployment lifecycle gets exactly one terminal event below; emitting
        # this intermediate error through the event sink would create two
        # visible failure messages for one deployment attempt.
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

        # If the new container was started but failed health check, we
        # must stop+remove it before rolling back so the name is free.
        # Capture internal container logs FIRST so operators can see why
        # the process exited (marked as deployment.container_logs).
        if new_container_started:
            try:
                from deployments.core.container_logs import capture_logs_for_deploy

                capture_logs_for_deploy(
                    config.name,
                    deploy_id=self.logger.deployment_id,
                    reason=detailed_message or exc.message or "deploy failure",
                    service_id=(config.labels or {}).get("service.id"),
                )
            except Exception:
                pass
            try:
                failed_container = Container(config.name)
                if failed_container.exists():
                    failed_container.stop(timeout=config.stop_timeout)
                    failed_container.remove()
            except Exception as cleanup_exc:
                self.logger.warning(
                    "cleanup",
                    f"Failed to remove failed new container: {cleanup_exc}",
                    progress=97,
                )

        # Clean up the renamed-old container too — restore_from_snapshot
        # will recreate the container at the original name from the
        # snapshot, so we don't need the renamed one.
        if renamed_old_name:
            self._cleanup_old_container(renamed_old_name, config.stop_timeout)

        if self._runtime_backend == "swarm":
            recovery = dict(
                (exc.details or {}).get("swarm_recovery")
                or self._swarm_recovery_context
                or {}
            )
            if not recovery:
                self.logger.warning(
                    "rollback",
                    "No Swarm mutation context was recorded for this failure; "
                    "leaving existing Swarm services untouched.",
                    progress=96,
                    details={"service": config.name},
                )
            else:
                swarm_performed, swarm_failed = self._recover_swarm_mutations(
                    recovery,
                    rollback_progress=96,
                )
                rollback_performed = rollback_performed or swarm_performed
                rollback_failed = rollback_failed or swarm_failed

        elif snapshot.image_ref:
            try:
                self.logger.warning("rollback", "Starting rollback.", progress=96)
                rollback_performed = self.rollback_manager.restore_from_snapshot(
                    snapshot, stop_timeout=config.stop_timeout,
                )
            except RollbackError as rollback_exc:
                rollback_failed = True
                self.logger.error(
                    "rollback",
                    rollback_exc.message,
                    progress=99,
                    details=rollback_exc.details,
                )
        else:
            self.logger.warning(
                "rollback",
                "No previous container to roll back to (first deploy).",
                progress=96,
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
        except Exception as exc2:
            self.logger.warning(
                "cleanup",
                f"Failed to prune dangling images: {exc2}",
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
                "http_status": (exc.details or {}).get("http_status"),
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
            previous_image_ref=snapshot.image_ref,
            rollback_performed=rollback_performed,
            rollback_failed=rollback_failed,
            error=exc.technical_message,
            stage=exc.stage,
            details={
                **exc.details,
                "error_code": exc.code,
                "error_category": exc.category,
                "recoverable": exc.recoverable,
                "user_message": exc.user_message,
                "technical_message": exc.technical_message,
                "rollback_performed": rollback_performed,
                "rollback_failed": rollback_failed,
            },
        )

    def _deploy_process_containers(
        self,
        config: DeploymentConfig,
        *,
        process_specs: list[dict[str, object]],
        runtime_environment: dict[str, str],
        volume_binds: dict,
    ) -> list[Container]:
        """Create revision-scoped non-web process containers."""
        containers: list[Container] = []
        deployment_id = str((config.labels or {}).get("deployment.id") or self.logger.deployment_id or "")
        service_id = str((config.labels or {}).get("service.id") or "")

        for raw in process_specs or []:
            if not raw.get("enabled", True):
                continue
            process_name = str(raw.get("name") or "process").strip().lower()
            if process_name in {"web", "http", "frontend"}:
                continue
            safe_process = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in process_name).strip("-") or "process"
            try:
                replicas = max(1, min(8, int(raw.get("replicas") or 1)))
            except (TypeError, ValueError):
                replicas = 1
            command = raw.get("command") or raw.get("entrypoint")
            if not command:
                raise DeploymentValidationError(
                    f"Process '{process_name}' has no command or entrypoint.",
                    details={"process": process_name},
                )

            process_env = dict(runtime_environment or {})
            process_env.update({str(k): str(v) for k, v in (raw.get("environment") or {}).items()})

            for replica in range(1, replicas + 1):
                name = canonical_process_name(
                    config.name,
                    safe_process,
                    replica,
                    deployment_id,
                )
                labels = {
                    "managed-by": "django-paas-deployer",
                    "deployment.id": deployment_id,
                    "service.id": service_id,
                    "process.name": safe_process,
                    "process.replica": str(replica),
                }
                container = Container(
                    name,
                    config.image_ref,
                    config.max_cpu,
                    config.max_ram,
                    [network.name for network in config.networks],
                    volume_binds,
                    config.read_only,
                    command=str(command),
                    environment=process_env,
                    labels=labels,
                    resource_limits=config.resource_limits,
                    restart_policy=(config.runtime_options or {}).get("restart_policy") or None,
                )
                self.logger.info(
                    "process_container_creation",
                    f"Creating process '{process_name}' replica {replica}.",
                    details={"container": name, "process": process_name, "replica": replica},
                )
                try:
                    container.create()
                    self._journal_resource(config, kind="process", name=name, state="created")
                    container.start()
                    self._journal_resource(config, kind="process", name=name, state="started")
                except Exception as exc:
                    self._journal_resource(config, kind="process", name=name, state="cleanup_pending", error=str(exc))
                    try:
                        if container.exists():
                            container.remove()
                            self._journal_resource(config, kind="process", name=name, state="retired")
                    except Exception as cleanup_exc:
                        self._journal_resource(config, kind="process", name=name, state="cleanup_pending", error=str(cleanup_exc))
                    raise
                containers.append(container)
                self._created_process_containers.append(container)

        return containers

    def _cleanup_previous_process_containers(self, config: DeploymentConfig) -> list[dict[str, object]]:
        """Remove previous deployment process containers idempotently."""
        service_id = str((config.labels or {}).get("service.id") or "")
        current_deployment = str((config.labels or {}).get("deployment.id") or self.logger.deployment_id or "")
        if not service_id:
            return []
        try:
            owned = Container.find_owned(service_id=service_id, all=True)
        except Exception as exc:
            return [{"resource": "process_containers", "severity": "critical", "reason": str(exc)}]
        failures: list[dict[str, object]] = []
        for resource in owned:
            labels = resource.labels or {}
            deployment_id = str(labels.get("deployment.id") or "")
            if deployment_id == current_deployment or not labels.get("process.name"):
                continue
            try:
                target = Container(resource.name)
                if target.exists():
                    target.stop(timeout=10)
                    target.remove()
            except Exception as exc:
                failures.append({"resource": resource.name, "severity": "critical", "reason": str(exc)})
        return failures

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

    @staticmethod
    def _assert_rolling_port_compatible(existing: Container, config: DeploymentConfig) -> None:
        """Reject legacy start-first replacement when host sockets would collide."""
        desired = dict((config.runtime_options or {}).get("port_bindings") or {})
        if not desired:
            return
        try:
            info = existing.inspect() or {}
        except Exception:
            # Unknown inspection cannot prove a conflict; fail closed before
            # mutation rather than risk a runtime create/rename race.
            raise DeploymentError(
                "The existing container port bindings could not be inspected before replacement.",
                stage="validation",
                code="LEGACY_PORT_INSPECTION_UNKNOWN",
                recoverable=True,
            )
        current = ((info.get("HostConfig") or {}).get("PortBindings") or {})
        collisions = []

        def _host_addresses_overlap(left: str, right: str) -> bool:
            # Docker's empty HostIp and wildcard addresses reserve all local
            # interfaces. Treat them as overlapping every concrete address.
            wildcard = {"", "0.0.0.0", "::", "[::]"}
            left = str(left or "").strip().lower()
            right = str(right or "").strip().lower()
            return left == right or left in wildcard or right in wildcard

        # Host socket allocation is independent of the container-side port.
        # A service changing 8000/tcp to 9000/tcp can still collide with the
        # previous service if both request 127.0.0.1:18765/tcp.
        old_bindings = []
        for old_container_port, old_items in current.items():
            old_protocol = str(old_container_port).rsplit("/", 1)[-1].lower()
            for old_binding in old_items or []:
                old_port = str(old_binding.get("HostPort") or "").strip()
                if not old_port or old_port == "0":
                    continue
                old_bindings.append(
                    {
                        "container_port": str(old_container_port),
                        "host_port": old_port,
                        "protocol": old_protocol,
                        "host_ip": str(old_binding.get("HostIp") or ""),
                    }
                )

        for container_port, bindings in desired.items():
            protocol = str(container_port).rsplit("/", 1)[-1].lower()
            for binding in bindings or []:
                host_port = str(binding.get("HostPort") or "").strip()
                # HostPort=0 asks Docker to allocate an ephemeral port. The
                # actual port is available only after create; two zero values
                # are not a collision and must be safe for start-first replace.
                if not host_port or host_port == "0":
                    continue
                host_ip = str(binding.get("HostIp") or "")
                for old_binding in old_bindings:
                    if (
                        old_binding["host_port"] == host_port
                        and old_binding["protocol"] == protocol
                        and _host_addresses_overlap(old_binding["host_ip"], host_ip)
                    ):
                        collisions.append(
                            {
                                "container_port": str(container_port),
                                "existing_container_port": old_binding["container_port"],
                                "host_port": host_port,
                                "protocol": protocol,
                                "host_ip": host_ip or "0.0.0.0",
                                "existing_host_ip": old_binding["host_ip"] or "0.0.0.0",
                            }
                        )
        if collisions:
            raise DeploymentError(
                "The legacy runtime cannot perform a start-first replacement with the same published host port.",
                stage="validation",
                code="LEGACY_START_FIRST_PORT_CONFLICT",
                user_message="This deployment reuses a published host port that is still owned by the running version.",
                details={"collisions": collisions, "routing_mode": "host_published"},
            )

    def _cleanup_created_process_containers(self, config: DeploymentConfig) -> list[dict[str, object]]:
        """Remove process resources created by this deployment; safe to repeat."""
        service_id = str((config.labels or {}).get("service.id") or "")
        deployment_id = str((config.labels or {}).get("deployment.id") or self.logger.deployment_id or "")
        if not service_id or not deployment_id:
            return []
        try:
            owned = Container.find_owned(service_id=service_id, all=True)
        except Exception as exc:
            return [{"resource": "process_containers", "severity": "critical", "reason": str(exc)}]
        failures: list[dict[str, object]] = []
        for resource in owned:
            labels = resource.labels or {}
            if str(labels.get("deployment.id") or "") != deployment_id or not labels.get("process.name"):
                continue
            try:
                target = Container(resource.name)
                if target.exists():
                    target.stop(timeout=10)
                    target.remove()
            except Exception as exc:
                failures.append({"resource": resource.name, "severity": "critical", "reason": str(exc)})
        return failures

    def _swarm_runtime(self) -> SwarmRuntime:
        runtime = getattr(self, "_swarm_runtime_instance", None)
        if runtime is None:
            runtime = SwarmRuntime()
            self._swarm_runtime_instance = runtime
        return runtime

    def _endpoint_labels(self, config: DeploymentConfig) -> dict[str, str]:
        """Generate Traefik routes for all public HTTP-family endpoints."""
        labels: dict[str, str] = {}
        endpoints = public_http_endpoints(config)
        if not endpoints:
            return labels
        labels["traefik.enable"] = "true"
        labels["traefik.docker.network"] = "proxy_net"
        priority = 10000
        for index, endpoint in enumerate(endpoints):
            if endpoint.protocol not in {"http", "https", "ws"}:
                continue
            router = f"{config.name}-ep-{index}-{endpoint.name}".replace("_", "-")
            safe_router = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in router).lower()
            hostname = resolve_public_host(config, endpoint)
            if not hostname:
                continue
            rule = f"Host(`{hostname}`)"
            if endpoint.path:
                rule += f" && PathPrefix(`{endpoint.path}`)"
            labels[f"traefik.http.routers.{safe_router}.rule"] = rule
            # Host Nginx terminates public TLS before forwarding to Traefik.
            # The compose stack exposes only Traefik's web entrypoint.
            middleware = f"{safe_router}-https"
            labels[f"traefik.http.middlewares.{middleware}.headers.customrequestheaders.X-Forwarded-Proto"] = "https"
            labels[f"traefik.http.routers.{safe_router}.entrypoints"] = "web"
            labels[f"traefik.http.routers.{safe_router}.middlewares"] = middleware
            labels[f"traefik.http.routers.{safe_router}.service"] = safe_router
            labels[f"traefik.http.routers.{safe_router}.priority"] = str(priority + index)
            labels[f"traefik.http.services.{safe_router}.loadbalancer.server.port"] = str(endpoint.target_port)
            health_path = endpoint.metadata.get("healthcheck_path")
            if health_path:
                labels[f"traefik.http.services.{safe_router}.loadbalancer.healthcheck.path"] = str(health_path)
                labels[f"traefik.http.services.{safe_router}.loadbalancer.healthcheck.interval"] = "2s"
                labels[f"traefik.http.services.{safe_router}.loadbalancer.healthcheck.timeout"] = "2s"
        return labels
    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _ensure_networks(self, config: DeploymentConfig):
        self.logger.info("network_creation", "Ensuring Docker networks exist.", progress=36)
        for spec in config.networks:
            Network(
                spec.name, spec.driver,
                internal=spec.internal, attachable=spec.attachable,
                labels=(
                    {"passdeployer.test_run": str(config.labels["passdeployer.test_run"])}
                    if config.labels.get("passdeployer.test_run") else None
                ),
            ).ensure()
            self.logger.info(
                "network_creation",
                f"Network '{spec.name}' is ready.",
                progress=38,
                details={"network": spec.name, "internal": spec.internal},
            )

    def _undo_rename(self, renamed_old_name: str, original_name: str) -> None:
        """Rename the old container back to its original name."""
        try:
            old = Container(renamed_old_name)
            if old.exists():
                old.rename(original_name)
                self.logger.info(
                    "container_replacement",
                    f"Renamed '{renamed_old_name}' back to '{original_name}'.",
                    progress=62,
                )
        except Exception as exc:
            self.logger.error(
                "rollback",
                f"Failed to undo rename '{renamed_old_name}' -> '{original_name}': {exc}",
                progress=99,
                details={"renamed_old_name": renamed_old_name, "error": str(exc)},
            )

    def _cleanup_old_container(self, renamed_old_name: str, stop_timeout: int) -> None:
        """Stop + remove the renamed-old container after the new one is healthy."""
        try:
            old = Container(renamed_old_name)
            if not old.exists():
                return True
            old.stop(timeout=stop_timeout)
            old.remove()
            self.logger.info(
                "cleanup",
                f"Removed old container '{renamed_old_name}'.",
                progress=98,
            )
            return True
        except Exception as exc:
            self.logger.warning(
                "cleanup",
                f"Failed to remove old container '{renamed_old_name}': {exc}",
                progress=99,
                details={"renamed_old_name": renamed_old_name, "error": str(exc), "cleanup_severity": "critical"},
            )
            return False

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
