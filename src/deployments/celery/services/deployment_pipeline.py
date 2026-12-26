"""Compatible deployment execution coordinator.

DeployService owns the Django application boundary. This coordinator routes
work to focused execution stages while DeploymentLifecycleExecutor remains
the only owner of the common runtime lifecycle.
"""
from __future__ import annotations

from typing import Any

from deploy.models import Deploy
from deployments.core.types import EndpointSpec, VolumeSpec
from deployments.core.runtime_graph import ServiceRuntimeGraph
from deployments.common.exceptions import DeploymentValidationError
from deployments.planning import ConfigurationResolver, DeploymentPlanCompiler
from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver

from .pipeline.helpers import (
    _merge_revision_runtime_environment,
    _docker_tag_from_deploy,
    _native_swarm_image_tag,
    _enforce_catalog_dockerfile_entrypoint_contract,
    _preserve_revision_build_files,
    _apply_explicit_docker_source_process_override,
    _ensure_legacy_app_public_endpoint,
    _docker_safe_tag,
)
from .pipeline.source_processing import process_deployment
from .pipeline.swarm_deployment import execute_swarm_deployment
from .pipeline.native_lifecycle import execute_native_swarm_lifecycle
from .pipeline.volumes import DeploymentVolumeResolver



class DeploymentExecutionPipeline:
    _LARAVEL_DEFAULT_VOLUMES = (
        ("storage", "/var/www/html/storage", 512),
        ("bootstrap-cache", "/var/www/html/bootstrap/cache", 128),
    )
    _LARAVEL_SQLITE_VOLUME = ("database", "/var/www/html/database", 256)

    def _process_deployment(
        self, deploy_item: Deploy, container_name: str,
        state_tracker: DjangoDeploymentState,
        *,
        task_id: str | None = None,
        activation_callback=None,
        force_rebuild: bool = False,
        deployment_lock=None,
    ):
        return process_deployment(self, deploy_item=deploy_item, container_name=container_name, state_tracker=state_tracker, task_id=task_id, activation_callback=activation_callback, force_rebuild=force_rebuild, deployment_lock=deployment_lock)
    def _execute_swarm_deployment(
        self, deploy_item: Deploy, container_name: str, platform: str,
        dockerfile_text: str, state_tracker: DjangoDeploymentState,
        *, cfg: dict, activation_callback=None, task_id: str | None = None,
        deployment_lock=None,
    ):
        return execute_swarm_deployment(self, deploy_item=deploy_item, container_name=container_name, platform=platform, dockerfile_text=dockerfile_text, state_tracker=state_tracker, cfg=cfg, activation_callback=activation_callback, task_id=task_id, deployment_lock=deployment_lock)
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
        return execute_native_swarm_lifecycle(deploy_item=deploy_item, container_name=container_name, state_tracker=state_tracker, cfg=cfg, execution_plan=execution_plan, deployment_lock=deployment_lock, dockerfile_text=dockerfile_text, zip_path=zip_path, platform=platform, resource_limits=resource_limits, build_resource_policy=build_resource_policy, build_options=build_options, runtime_options=runtime_options, networks=networks, volume_specs=volume_specs, endpoint_specs=endpoint_specs, environment=environment, port=port, server_type=server_type, celery=celery, celery_beat=celery_beat, entry_point=entry_point, worker_count=worker_count, runtime_version=runtime_version, package_manager=package_manager, working_directory=working_directory, build_dir=build_dir, install_command=install_command, build_command=build_command, start_command=start_command, frontend=frontend, document_root=document_root, static_dir=static_dir, media_dir=media_dir, url_handling=url_handling, healthcheck_path=healthcheck_path, healthcheck_expected_status=healthcheck_expected_status, healthcheck_timeout=healthcheck_timeout)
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
        """Compatibility facade for native plan compilation."""
        from .native_plan import NativeDeploymentPlanCompiler

        return NativeDeploymentPlanCompiler(
            configuration_resolver=ConfigurationResolver(),
            runtime_selection_resolver=DjangoRuntimeSelectionResolver(),
            plan_compiler=DeploymentPlanCompiler(),
        ).compile(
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
            image_tag_factory=_native_swarm_image_tag,
        )
    @staticmethod
    def _get_volumes_for_service(service):
        return DeploymentVolumeResolver._get_volumes_for_service(service)

    @classmethod
    def _ensure_laravel_volumes(cls, service, platform: str, *, db_connection: str | None = None) -> None:
        return DeploymentVolumeResolver._ensure_laravel_volumes(
            service=service, platform=platform, db_connection=db_connection
        )

    @classmethod
    def _ensure_docker_source_volumes(cls, service, volume_defs: list[dict]) -> None:
        return DeploymentVolumeResolver._ensure_docker_source_volumes(
            service=service, volume_defs=volume_defs
        )

    @staticmethod
    def _volume_specs(deploy_item: Deploy, platform: str | None = None) -> list:
        return DeploymentVolumeResolver._volume_specs(
            deploy_item=deploy_item, platform=platform
        )
