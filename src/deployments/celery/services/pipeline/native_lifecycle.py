"""Deployment execution stage implementation.

The stage functions are called by DeploymentExecutionPipeline. They do not
own deployment lifecycle sequencing; that remains with DeploymentLifecycleExecutor.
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

from ...service_status import ServiceStateManager
from ...validators import DeploymentValidator
from ...helpers import DeploymentHelper

from typing import Any


logger = logging.getLogger(__name__)

from .helpers import _native_swarm_image_tag

logger = logging.getLogger(__name__)

def execute_native_swarm_lifecycle(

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
    """Execute the production Swarm path through the native lifecycle contract."""
    import hashlib
    import json
    import platform as platform_module
    from dataclasses import replace

    from deployments.runtime.contract import RuntimeIdentity
    from deploy.models import BuildArtifact, Release

    resolver = DjangoRuntimeSelectionResolver()
    selection = resolver.resolve(
        service=deploy_item.service,
        revision=getattr(deploy_item, "revision", None),
        deployment=deploy_item,
        probe=True,
    )
    if selection.backend != RuntimeBackend.SWARM.value:
        raise RuntimeUnavailableError(
            "The selected runtime backend is not Docker Swarm.",
            code="runtime_backend_mismatch",
            details={"backend": selection.backend},
        )

    tag = _native_swarm_image_tag(deploy_item.version, deploy_item.release_id)
    build_networks = [
        NetworkSpec(name=str(name), driver=str(driver or "overlay"))
        for name, driver in networks
    ]
    deployment_deadline = DeploymentDeadline.from_deployment(deploy_item)
    build_config = DeploymentConfig(
        name=container_name,
        tag=tag,
        zip_path=zip_path,
        dockerfile_template=dockerfile_text,
        max_cpu=float(resource_limits.get("cpu") or 1.0),
        max_ram=int(resource_limits.get("memory_mb") or 512),
        networks=build_networks,
        volumes=list(volume_specs),
        port=port,
        read_only=bool(runtime_options.get("read_only", getattr(deploy_item.service, "read_only", True))),
        platform=platform,
        platform_type=str(getattr(getattr(deploy_item.service, "plan", None), "plan_type", "") or ""),
        runtime_version=runtime_version,
        package_manager=package_manager,
        working_directory=working_directory,
        build_dir=build_dir,
        install_command=install_command,
        build_command=build_command,
        start_command=start_command,
        frontend=dict(frontend or {}),
        static_dir=static_dir,
        media_dir=media_dir,
        environment=dict(environment),
        server_type=server_type,
        celery=celery,
        celery_beat=celery_beat,
        entry_point=entry_point,
        worker_count=int(worker_count or 1),
        resource_limits=dict(resource_limits),
        build_options=dict(build_options),
        build_resource_policy=dict(build_resource_policy),
        runtime_options=dict(runtime_options),
        labels={
            **dict(cfg.get("labels") or {}),
            "deployment.id": str(deploy_item.pk),
            "service.id": str(deploy_item.service_id),
            "revision.id": str(getattr(deploy_item, "revision_id", "") or ""),
            "managed-by": "django-paas-deployer",
        },
        public_host=cfg.get("public_host") or cfg.get("domain"),
        health_timeout=int(float(cfg.get("health_timeout") or 60)),
        health_interval=float(cfg.get("health_interval") or 1.0),
        healthcheck_path=healthcheck_path,
        healthcheck_expected_status=tuple(healthcheck_expected_status or (200, 204)),
        healthcheck_timeout=float(healthcheck_timeout or 5.0),
        document_root=document_root,
        url_handling=dict(url_handling or {}),
        endpoints=list(endpoint_specs),
    )

    def publish(event: DeploymentExecutionEvent) -> None:
        state_tracker.event_sink(
            DeploymentEvent(
                stage=event.stage,
                message=event.message,
                level=event.level,
                progress=event.progress,
                details=dict(event.details or {}),
            )
        )

    operation_key = (
        f"deploy:{deploy_item.pk}:"
        f"revision:{getattr(deploy_item, 'revision_id', '') or 'none'}"
    )
    context = DeploymentExecutionContext(
        deployment_id=str(deploy_item.pk),
        service_id=str(deploy_item.service_id),
        revision_id=str(getattr(deploy_item, "revision_id", "") or "") or None,
        worker_task_id=str(getattr(deploy_item, "execution_task_id", "") or "") or None,
        operation_key=operation_key,
        expected_lifecycle_generation=int(
            getattr(deploy_item, "expected_lifecycle_generation", 0) or 0
        ),
        current_lifecycle_generation=lambda sid=str(deploy_item.service_id): (
            Service.objects.filter(pk=sid)
            .values_list("lifecycle_generation", flat=True)
            .first()
        ),
        expected_previous_deploy_id=(
            str(getattr(deploy_item, "previous_deploy_id", "") or "") or None
        ),
        enforce_previous_deploy=True,
        runtime_selection=replace(
            selection,
            required_capabilities=execution_plan.required_capabilities,
        ),
        owns_execution=lambda: (
            deployment_lock is None or deployment_lock.assert_held()
        ) and StateManager.heartbeat_deploy(
            deploy_item.pk,
            task_id=getattr(deploy_item, "execution_task_id", None),
            stage="native_execution",
        ),
        cancellation_requested=lambda: bool(
            Deploy.objects.filter(pk=deploy_item.pk)
            .values_list("cancel_requested", flat=True)
            .first()
        ),
        publish=publish,
    )
    store = DjangoDeploymentLifecycleStore(
        int(deploy_item.pk),
        task_id=getattr(deploy_item, "execution_task_id", None),
        expected_active_revision_id=str(
            getattr(deploy_item, "expected_active_revision_id", "") or ""
        ),
        allow_active_revision_replacement=True,
    )
    runtime = resolver.registry.resolve_adapter(selection)

    def build_plan(current_context):
        current_context.assert_can_continue()
        current_context.emit(
            "prepare_resources",
            "Preparing the immutable application artifact.",
            progress=15,
        )

        from deploy.base_images import ensure_base_images
        from deployments.core.converter import convert_zip_to_tar
        from deployments.core.dockerfile import DockerfileGenerator
        from deployments.core.manager.image_manager import Image
        from deploy.build_cache import get_build_cache_sources

        resolved_bases = ensure_base_images(
            build_config,
            build_policy=dict(build_resource_policy),
            logger_sink=None,
            deployment_id=deploy_item.pk,
            cancel_check=current_context.runtime_cancel_check,
            ownership_check=current_context.assert_owner,
        )
        resolved_build_config = replace(
            build_config,
            base_images=dict(resolved_bases or {}),
        )

        tar_stream = convert_zip_to_tar(zip_path)
        rendered_dockerfile = DockerfileGenerator().render(
            platform=platform,
            dockerfile_template=dockerfile_text,
            tar_stream=tar_stream,
            config=resolved_build_config,
            logger=None,
        )

        # The catalog Dockerfile owns its image-level ENTRYPOINT. Validate
        # the rendered artifact before building so renderer regressions are
        # caught at the artifact boundary rather than surfacing as a
        # misleading 180-second runtime-readiness timeout.
        catalog_entrypoint_expected = None
        if str(cfg.get("source_kind") or "").strip().lower() == "catalog":
            import json as _json
            entrypoint_match = re.search(
                r"^\s*ENTRYPOINT\s+(\[.*\])\s*$",
                rendered_dockerfile,
                flags=re.MULTILINE | re.IGNORECASE,
            )
            if entrypoint_match:
                try:
                    parsed_entrypoint = _json.loads(entrypoint_match.group(1))
                except Exception:
                    parsed_entrypoint = None
                if isinstance(parsed_entrypoint, list):
                    catalog_entrypoint_expected = [str(item) for item in parsed_entrypoint]

        if catalog_entrypoint_expected is not None:
            logger.info(
                "Catalog artifact contract: rendered ENTRYPOINT=%r",
                catalog_entrypoint_expected,
            )

        current_context.assert_can_continue()
        current_context.emit(
            "image_build",
            "Building the immutable application artifact.",
            progress=25,
        )

        cache_sources = get_build_cache_sources(str(deploy_item.pk))
        revision_build_files = dict(
            build_options.get("revision_build_files") or {}
        )
        if str(cfg.get("source_kind") or "").strip().lower() == "catalog":
            logger.info(
                "Catalog build context files: count=%d names=%s",
                len(revision_build_files),
                sorted(revision_build_files.keys()),
            )
        image = Image(
            container_name,
            tag,
            rendered_dockerfile,
            tar_stream,
            max_cpu=build_config.max_cpu,
            max_ram=build_config.max_ram,
            build_options=dict(build_options),
            build_resource_policy=dict(build_resource_policy),
            deployment_id=deploy_item.pk,
            cache_sources=cache_sources,
            build_labels={
                "io.passdeployer.deployment": str(deploy_item.pk),
                "io.passdeployer.service": str(deploy_item.service_id),
                "io.passdeployer.revision": str(deploy_item.revision_id or ""),
            },
        )
        built_image = image.create(
            cancel_check=current_context.cancellation_requested,
            timeout_seconds=deployment_deadline.bound(3600.0) or 0.0,
        )
        # Native Swarm builds use immutable release tags, but historically
        # bypassed BuildCacheArtifact registration (which the legacy
        # orchestrator performs). This left app-* release tags invisible
        # to retention and Service-delete cleanup.
        try:
            from deploy.build_cache import (
                record_application_image,
                enforce_service_cache_quota,
                enforce_user_cache_quota,
            )
            cache_artifact = record_application_image(str(deploy_item.pk), built_image)
            enforce_service_cache_quota(str(cache_artifact.service_id))
            enforce_user_cache_quota(str(cache_artifact.user_id))
        except Exception:
            # Cache accounting is retention metadata. Its failure must not
            # turn a valid image build into a failed deployment; image labels
            # remain as the cleanup/reconciliation fallback.
            logger.warning(
                "Native application image-cache accounting failed for deployment %s.",
                deploy_item.pk,
                exc_info=True,
            )
        current_context.assert_can_continue()

        attrs = getattr(built_image, "attrs", {}) or {}
        if catalog_entrypoint_expected is not None:
            image_config = dict(attrs.get("Config") or {})
            observed_entrypoint = image_config.get("Entrypoint")
            observed_cmd = image_config.get("Cmd")
            logger.info(
                "Catalog artifact contract: built Config.Entrypoint=%r Config.Cmd=%r",
                observed_entrypoint,
                observed_cmd,
            )
            if [str(item) for item in (observed_entrypoint or [])] != catalog_entrypoint_expected:
                raise DeploymentValidationError(
                    "The built catalog image does not preserve its Dockerfile ENTRYPOINT.",
                    stage="image_build",
                    code="CATALOG_IMAGE_ENTRYPOINT_MISMATCH",
                    user_message=(
                        "The application artifact was built with an invalid runtime entrypoint. "
                        "The deployment was stopped before Swarm startup."
                    ),
                    details={
                        "expected_entrypoint": catalog_entrypoint_expected,
                        "observed_entrypoint": observed_entrypoint,
                        "observed_cmd": observed_cmd,
                        "source_kind": str(cfg.get("source_kind") or ""),
                        "dockerfile_entrypoint_present": True,
                    },
                )
        repo_digests = list(attrs.get("RepoDigests") or ())
        artifact_digest = str(
            str(repo_digests[0]).split("@", 1)[-1]
            if repo_digests and "@" in str(repo_digests[0])
            else getattr(built_image, "id", "") or ""
        )
        if not artifact_digest:
            raise DeploymentValidationError(
                "The Docker builder returned no immutable artifact digest.",
                stage="image_build",
                code="ARTIFACT_DIGEST_MISSING",
                user_message="The application artifact could not be given an immutable identity.",
            )

        source_hasher = hashlib.sha256()
        with open(zip_path, "rb") as source_file:
            for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                source_hasher.update(chunk)
        source_digest = source_hasher.hexdigest()
        build_definition_digest = hashlib.sha256(
            json.dumps(
                {
                    "platform": platform,
                    "dockerfile": rendered_dockerfile,
                    "build_options": dict(build_options),
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
        base_image_digests = sorted({
            str(value).split("@", 1)[-1]
            for value in dict(resolved_build_config.base_images or {}).values()
            if "@sha256:" in str(value)
        })

        from deployments.runtime.artifacts import ArtifactReference

        current_context.assert_can_continue()
        published = runtime.artifact_registry.ensure_available(
            ArtifactReference(
                digest=artifact_digest,
                image_ref=str(container_name + ":" + tag),
                source_digest=source_digest,
            ),
            service_name=container_name,
            tag=tag,
            operation_key=current_context.operation_key,
        )
        published_image_ref = str(published.image_ref)

        artifact, _ = BuildArtifact.objects.get_or_create(
            digest=artifact_digest,
            defaults={
                "image_ref": published_image_ref,
                "source_digest": source_digest,
                "build_definition_digest": build_definition_digest,
                "base_image_digests": base_image_digests,
                "build_context_identity": source_digest,
                "builder_backend": "docker-engine-buildkit",
                "platform_architecture": str(platform_module.machine() or ""),
                "provenance": {
                    "deployment_id": str(deploy_item.pk),
                    "service_id": str(deploy_item.service_id),
                    "revision_id": str(deploy_item.revision_id or ""),
                },
                "created_by_id": getattr(deploy_item, "created_by_id", None),
            },
        )

        runtime_plan = replace(
            execution_plan,
            runtime_selection=replace(
                execution_plan.runtime_selection,
                availability=selection.availability,
            ),
            image_ref=str(artifact.image_ref),
            artifact_digest=str(artifact.digest),
            release_id=None,
            labels={
                **dict(getattr(execution_plan, "labels", {}) or {}),
                "deployment.id": str(deploy_item.pk),
                "service.id": str(deploy_item.service_id),
                "revision.id": str(deploy_item.revision_id or ""),
                "artifact.digest": str(artifact.digest),
                "managed-by": "django-paas-deployer",
            },
        )
        configured_release_spec = dict(getattr(runtime_plan, "release_spec", {}) or {})
        if not configured_release_spec and platform == "laravel" and bool(cfg.get("migrate", True)):
            primary_replicas = 1
            primary_process = next(
                (
                    item for item in getattr(runtime_plan.process_graph, "processes", ())
                    if str(getattr(item, "name", "")).lower() == "web"
                ),
                None,
            )
            if primary_process is not None:
                primary_replicas = int(getattr(primary_process, "replicas", 1) or 1)
            configured_release_spec = ReleaseSpec(
                command=("php", "artisan", "migrate", "--force"),
                timeout=float(cfg.get("release_command_timeout") or 300.0),
                failure_policy="block",
                run_once=(primary_replicas == 1),
                idempotency_key=f"release:{deploy_item.revision_id}:laravel-migrate",
                execution_backend="runtime-entrypoint",
            ).as_dict()
            runtime_plan = replace(
                runtime_plan,
                release_spec=configured_release_spec,
            )
        if configured_release_spec.get("command"):
            runtime_plan = replace(
                runtime_plan,
                release_spec=configured_release_spec,
            )

        runtime_spec = RuntimeSpec.from_plan(
            runtime_plan,
            image_digest=str(artifact.digest),
        )
        previous_release = (
            Release.objects.filter(
                service_id=deploy_item.service_id,
                status="promoted",
            )
            .order_by("-promoted_at", "-created_at")
            .first()
        )
        release_spec = dict(getattr(runtime_plan, "release_spec", {}) or {})
        fingerprint = Release.fingerprint(
            service_id=deploy_item.service_id,
            revision_id=deploy_item.revision_id,
            artifact_digest=artifact.digest,
            runtime_spec=runtime_spec.as_dict(),
            rollout_policy=dict(getattr(runtime_plan, "rollout_policy", {}) or {}),
            health_policy=dict(getattr(runtime_plan, "health_policy", {}) or {}),
            release_command=release_spec,
        )
        release, _ = Release.objects.get_or_create(
            identity_fingerprint=fingerprint,
            defaults={
                "service_id": deploy_item.service_id,
                "revision_id": deploy_item.revision_id,
                "artifact_id": artifact.pk,
                "runtime_spec": runtime_spec.as_dict(),
                "rollout_policy": dict(getattr(runtime_plan, "rollout_policy", {}) or {}),
                "health_policy": dict(getattr(runtime_plan, "health_policy", {}) or {}),
                "release_command": release_spec,
                "previous_release_id": getattr(previous_release, "pk", None),
                "provenance": {
                    "source_digest": source_digest,
                    "build_definition_digest": build_definition_digest,
                    "artifact_digest": artifact.digest,
                },
                "created_by_id": getattr(deploy_item, "created_by_id", None),
            },
        )
        runtime_plan = replace(runtime_plan, release_id=str(release.pk))
        if release.status != "ready":
            Release.objects.filter(pk=release.pk).update(
                status="ready",
                updated_at=__import__("django.utils.timezone", fromlist=["now"]).now(),
            )

        if previous_release is not None and getattr(previous_release, "artifact_id", None):
            # Rollback must use the previous revision's versioned secrets,
            # not the current deployment environment. The graph remains
            # runtime-neutral; resolved secret values are supplied at this
            # Django/application boundary.
            previous_config = materialize_revision_config(previous_release.revision)
            previous_graph = ServiceRuntimeGraph.from_revision(previous_release.revision)
            previous_identity = replace(
                runtime_plan.identity,
                revision_id=str(previous_release.revision_id),
            )
            previous_runtime = dict(previous_release.runtime_spec or {})
            previous_options = dict(
                previous_runtime.get("runtime_options")
                or runtime_plan.runtime_options
                or {}
            )
            rollback_plan = replace(
                runtime_plan,
                identity=previous_identity,
                process_graph=previous_graph,
                image_ref=str(previous_release.artifact.image_ref),
                artifact_digest=str(previous_release.artifact.digest),
                release_id=str(previous_release.pk),
                environment=dict(
                    previous_config.get("env")
                    or previous_config.get("environment")
                    or previous_graph.runtime_environment
                    or {}
                ),
                runtime_options=previous_options,
                release_spec=dict(previous_release.release_command or {}),
                health_policy=dict(previous_release.health_policy or {}),
                rollout_policy=dict(previous_release.rollout_policy or {}),
                labels={
                    **dict(getattr(runtime_plan, "labels", {}) or {}),
                    "release.id": str(previous_release.pk),
                    "revision.id": str(previous_release.revision_id),
                    "artifact.digest": str(previous_release.artifact.digest),
                    "deployment.id": str(deploy_item.pk),
                    "service.id": str(deploy_item.service_id),
                    "managed-by": "django-paas-deployer",
                },
                rollback_plan=None,
            )
        else:
            rollback_plan = None

        runtime_plan = replace(
            runtime_plan,
            rollback_plan=rollback_plan,
        )
        runtime_spec = RuntimeSpec.from_plan(
            runtime_plan,
            image_digest=str(artifact.digest),
        )
        Deploy.objects.filter(pk=deploy_item.pk).update(
            release_reference=release,
            artifact=artifact,
            image_ref=artifact.image_ref,
            image_digest=artifact.digest,
            runtime_revision_id=str(deploy_item.revision_id or ""),
            runtime_spec=runtime_spec.as_dict(),
            runtime_spec_sha256=runtime_spec.sha256,
            source_revision=source_digest,
        )
        current_context.emit(
            "artifact",
            "Immutable artifact and Release prepared.",
            progress=40,
            details={
                "artifact_digest": str(artifact.digest),
                "release_id": str(release.pk),
            },
        )
        return runtime_plan

    strategy = CallbackDeploymentStrategy(build_plan=build_plan)
    result = DeploymentLifecycleExecutor(store).execute(
        context,
        strategy,
        runtime,
        readiness_timeout=(
            deployment_deadline.bound(
                max(
                    180.0,
                    float(cfg.get("start_timeout") or 45.0),
                    float(cfg.get("health_timeout") or healthcheck_timeout or 60.0),
                )
            )
            or 0.0
        ),
    )
    if result.success:
        return result
    if result.status == "cancelled":
        return result
    error = result.error
    raise OrchestratorDeploymentError(
        str(getattr(error, "user_message", None) or "Native deployment failed."),
        stage=str(getattr(error, "stage", None) or "deployment_execution"),
        user_message=str(getattr(error, "user_message", None) or "Deployment failed."),
        technical_message=str(
            getattr(error, "technical_message", None)
            or getattr(error, "message", None)
            or error
            or ""
        ),
        code=str(getattr(error, "code", None) or "DEPLOYMENT_NATIVE_FAILED"),
        category=str(getattr(error, "category", None) or "deployment_error"),
        recoverable=bool(getattr(error, "recoverable", False)),
        details=dict(result.details or {}),
    )
