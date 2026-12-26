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

from .helpers import (
    _merge_revision_runtime_environment,
    _docker_tag_from_deploy,
    _native_swarm_image_tag,
    _enforce_catalog_dockerfile_entrypoint_contract,
    _preserve_revision_build_files,
    _apply_explicit_docker_source_process_override,
    _ensure_legacy_app_public_endpoint,
)
def execute_swarm_deployment(
    pipeline, deploy_item: Deploy, container_name: str, platform: str,
    dockerfile_text: str, state_tracker: DjangoDeploymentState,
    *, cfg: dict, activation_callback=None, task_id: str | None = None,
    deployment_lock=None,
):
    service = deploy_item.service
    # cfg is resolved by _process_deployment and explicitly handed to this
    # stage.  Re-parsing Deploy.config here was the source of hidden
    # configuration coupling and allowed path state to escape its scope.
    build_options = dict(cfg.get("build_options") or {})
    runtime_options = dict(cfg.get("runtime_options") or {})
    plan_cpu = getattr(getattr(service, "plan", None), "max_cpu", None)
    plan_ram = getattr(getattr(service, "plan", None), "max_ram", None)
    resource_limits = runtime_limits(service.plan)
    build_resource_policy = build_limits(service.plan)
    detected_project_cfg = runtime_options.get("project_cfg") or {}
    build_command = cfg.get("build_command") or build_options.get("build_command") or detected_project_cfg.get("build_command")
    install_command = cfg.get("install_command") or build_options.get("install_command") or detected_project_cfg.get("install_command")
    build_dir = cfg.get("build_dir") or build_options.get("build_dir") or detected_project_cfg.get("build_dir")
    package_manager = cfg.get("package_manager") or build_options.get("package_manager") or detected_project_cfg.get("package_manager")

    healthcheck_path = cfg.get("healthcheck_path") or runtime_options.get("healthcheck_path")
    expected_status = cfg.get("healthcheck_expected_status") or runtime_options.get("healthcheck_expected_status") or (200, 204)
    healthcheck_timeout = cfg.get("healthcheck_timeout") or runtime_options.get("healthcheck_timeout") or 5.0

    # Port resolution: explicit config > platform default.
    raw_port = cfg.get("port")
    if raw_port is not None and str(raw_port).strip() != "":
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            port = default_ports.get(platform)
    else:
        port = default_ports.get(platform)

    environment = dict(cfg.get("env") or cfg.get("environment") or {})
    environment = {str(k): str(v) for k, v in environment.items()}
    build_environment = {
        str(k): str(v)
        for k, v in dict(cfg.get("build_env") or {}).items()
    }

    # The revision is the normalized runtime graph boundary. Legacy
    # profile keys are still accepted, but endpoint publication,
    # processes, networks and environment are derived from the graph.
    runtime_graph = (
        ServiceRuntimeGraph.from_revision(deploy_item.revision)
        if getattr(deploy_item, "revision_id", None)
        else None
    )
    if runtime_graph is not None:
        # Graph snapshots deliberately omit secret-backed environment rows;
        # the materialized revision config above contains their exact
        # versioned values. Replacing this environment outright silently
        # drops credentials (for example WordPress DB/admin passwords).
        environment = _merge_revision_runtime_environment(
            runtime_graph.runtime_environment,
            environment,
            getattr(deploy_item.revision, "secret_refs", None),
        )
        build_environment.update(runtime_graph.build_environment)
        cfg["processes"] = [
            {
                "name": process.name,
                "process_type": process.process_type,
                "command": process.command,
                "entrypoint": process.entrypoint,
                "replicas": process.replicas,
                "enabled": process.enabled,
            }
            for process in runtime_graph.processes
        ]
        cfg["endpoints"] = runtime_graph.public_endpoints()
        runtime_options["processes"] = [
            {
                "name": process.name,
                "process_type": process.process_type,
                "command": process.command,
                "entrypoint": process.entrypoint,
                "replicas": process.replicas,
                "enabled": process.enabled,
                "environment": process.environment,
            }
            for process in runtime_graph.processes
        ]
        if runtime_graph.networks:
            cfg["networks"] = list(runtime_graph.networks)
        runtime_options.setdefault("exposed_ports", runtime_graph.exposed_ports())
        runtime_options.setdefault("port_bindings", runtime_graph.port_bindings())
        runtime_options["public_endpoints"] = runtime_graph.public_endpoints()
        primary_endpoint = runtime_graph.primary_public_endpoint()
        if primary_endpoint is not None:
            port = primary_endpoint.target_port
            if primary_endpoint.hostname:
                cfg["public_host"] = primary_endpoint.hostname


    # Docker-source runtime metadata intentionally overrides the stale
    # revision graph for this source kind. The immutable revision still
    # carries the original service intent, while the uploaded Docker
    # source is the authority for its own Compose runtime semantics.
    docker_runtime_source = cfg.get("docker_source_runtime") or {}
    if platform == "docker" and docker_runtime_source:
        source_environment = {
            str(k): str(v)
            for k, v in dict(docker_runtime_source.get("environment") or {}).items()
        }
        explicit_environment = {
            str(k): str(v)
            for k, v in dict(cfg.get("env") or cfg.get("environment") or {}).items()
        }
        environment = {**source_environment, **explicit_environment}
        cfg["environment"] = dict(environment)
        if docker_runtime_source.get("read_only"):
            runtime_options["read_only"] = True
        if docker_runtime_source.get("working_directory"):
            runtime_options["working_directory"] = str(docker_runtime_source["working_directory"])
        if docker_runtime_source.get("port"):
            port = int(docker_runtime_source["port"])
        if docker_runtime_source.get("healthcheck_path"):
            healthcheck_path = str(docker_runtime_source["healthcheck_path"])
        if docker_runtime_source.get("healthcheck_timeout"):
            healthcheck_timeout = float(docker_runtime_source["healthcheck_timeout"])
        command = docker_runtime_source.get("entrypoint") or docker_runtime_source.get("command")
        if docker_runtime_source.get("entrypoint") and docker_runtime_source.get("command"):
            command = f"{docker_runtime_source['entrypoint']} {docker_runtime_source['command']}".strip()
        if command:
            cfg["start_command"] = str(command)
        runtime_options["docker_source_labels"] = dict(docker_runtime_source.get("labels") or {})
        if docker_runtime_source.get("public") and docker_runtime_source.get("port"):
            runtime_options["docker_source_public"] = True
        cfg["runtime_options"] = runtime_options


    # URL handling is intentionally scoped: it can change the public/asset
    # URL policy without disabling platform detection, builds or static
    # serving. Explicit environment values always win.
    url_handling = dict(cfg.get("url_handling") or {}) if isinstance(cfg.get("url_handling"), dict) else {}
    url_mode = str(url_handling.get("mode") or "auto").strip().lower()
    try:
        from core import settings_service as _core_settings
        if not _core_settings.auto_public_url_handling() and url_mode == "auto":
            url_mode = "disabled"
    except Exception:
        pass
    if url_mode not in {"auto", "disabled", "custom"}:
        raise OrchestratorDeploymentError(
            "Invalid url_handling.mode; expected auto, disabled, or custom."
        )
    custom_public_url = str(
        url_handling.get("public_url") or cfg.get("public_url") or ""
    ).strip()
    custom_asset_url = str(
        url_handling.get("asset_url") or cfg.get("asset_url") or ""
    ).strip()
    if url_mode == "custom":
        import re as _re
        for _label, _value in (("public_url", custom_public_url), ("asset_url", custom_asset_url)):
            if _value and not _re.match(r"^https?://[^\s'\"`;&|<>]+/?$", _value):
                raise OrchestratorDeploymentError(f"Invalid custom {_label}: {_value!r}")

    # Laravel/PHP defaults when root FS may be read-only: app reads these
    # from the process environment even without a writable .env file.
    if platform in ("laravel", "php", "lumen", "symfony"):
        # The public deployment endpoint is HTTPS while Traefik forwards
        # traffic to the container over HTTP. Laravel otherwise may build
        # absolute asset URLs with http://, causing browser Mixed Content
        # blocks for Vite CSS/JS. Keep explicit tenant settings intact and
        # provide secure platform defaults for APP_URL/ASSET_URL.
        try:
            from django.conf import settings as _django_settings
            _deployment_domain = str(getattr(_django_settings, "DEPLOYMENT_DOMAIN", "") or "").strip().strip(".")
        except Exception:
            _deployment_domain = ""
        try:
            _service_host = str(service.get_docker_service_name() or "").strip()
        except Exception:
            _service_host = ""
        if url_mode != "disabled":
            _auto_public_url = ""
            if _deployment_domain and _service_host:
                _auto_public_url = f"https://{_service_host}.{_deployment_domain}"
            _public_url = custom_public_url if url_mode == "custom" and custom_public_url else _auto_public_url
            _asset_url = custom_asset_url if url_mode == "custom" and custom_asset_url else _public_url
            if _public_url:
                environment.setdefault("APP_URL", _public_url)
                environment.setdefault("PUBLIC_URL", _public_url)
            if _asset_url:
                environment.setdefault("ASSET_URL", _asset_url)
            # Keep proxy HTTPS detection automatic unless the entire URL
            # policy is explicitly disabled.
            environment.setdefault("HTTPS", "on")
            environment.setdefault("REQUEST_SCHEME", "https")
            environment.setdefault("TRUSTED_PROXIES", "*")

        environment.setdefault("LOG_CHANNEL", "stderr")
        environment.setdefault("SESSION_DRIVER", "file")
        environment.setdefault("CACHE_STORE", "file")
        environment.setdefault("CACHE_DRIVER", "file")
        environment.setdefault("QUEUE_CONNECTION", "sync")
        if not environment.get("APP_KEY"):
            # Generate a stable-enough key for this deploy so encryption works.
            # Prefer value from deploy config if the user set one later.
            import base64
            import os as _os

            environment["APP_KEY"] = "base64:" + base64.b64encode(
                _os.urandom(32)
            ).decode("ascii")
        environment.setdefault("APP_ENV", "production")

        db_conn = (
            environment.get("DB_CONNECTION")
            or cfg.get("db_connection")
            or cfg.get("database")
            or cfg.get("DB_CONNECTION")
            or ""
        )
        db_conn = str(db_conn).strip().lower()
        if not db_conn:
            db_conn = "sqlite"
        environment["DB_CONNECTION"] = db_conn
        if db_conn == "sqlite":
            environment.setdefault(
                "DB_DATABASE", "/var/www/html/database/database.sqlite"
            )
            environment.setdefault("SESSION_DRIVER", "file")
            environment.setdefault("CACHE_STORE", "file")

        fb = (
            cfg.get("front_build_platform")
            or cfg.get("frontend")
            or cfg.get("frontend_build")
            or environment.get("FRONT_BUILD_PLATFORM")
            or ""
        )
        if fb:
            environment["FRONT_BUILD_PLATFORM"] = str(fb).strip().lower()

    server_type = (
        getattr(deploy_item, "server_type", None)
        or cfg.get("server_type")
        or getattr(service, "server_type", None)
    )
    # Consume the normalized source identity handed into this method;
    # _process_deployment owns the revision snapshot local.
    catalog_source_kind = str(
        cfg.get("source_kind")
        or getattr(service, "source_kind", "")
    ).strip().lower()
    entry_point = (
        getattr(deploy_item, "entry_point", None)
        or cfg.get("entry_point")
        or getattr(service, "entry_point", None)
    )
    # The assignment above intentionally preserves legacy compatibility data,
    # but a catalog Dockerfile-owned ENTRYPOINT is immutable image metadata and
    # must never be reintroduced into DeploymentConfig after normalization.
    if (
        catalog_source_kind == "catalog"
        and re.search(
            r"^\s*ENTRYPOINT\s+",
            dockerfile_text,
            flags=re.MULTILINE | re.IGNORECASE,
        )
    ):
        entry_point = None
    celery = as_bool(
        getattr(deploy_item, "celery", False)
        or cfg.get("celery")
        or getattr(service, "celery", False)
    )
    celery_beat = as_bool(
        getattr(deploy_item, "celery_beat", False)
        or cfg.get("celery_beat")
        or getattr(service, "celery_beat", False)
    ) and celery

    celery_app = cfg.get("celery_app") or cfg.get("celery_module") or None

    # ------------------------------------------------------------------
    # worker_count is server-owned. Tenant config is ignored.
    # ------------------------------------------------------------------
    explicit_workers = False
    worker_count = derive_worker_count(service.plan)

    logger.info(
        "Orchestrator options for %s: platform=%s celery=%s celery_beat=%s "
        "server_type=%s entry_point=%s celery_app=%s worker_count=%s "
        "(explicit=%s plan_cpu=%s plan_ram=%s)",
        container_name, platform, celery, celery_beat,
        server_type, entry_point, celery_app, worker_count,
        explicit_workers, plan_cpu, plan_ram,
    )

    endpoint_specs = []
    if platform == "docker" and docker_runtime_source.get("port"):
        endpoint_specs.append(
            EndpointSpec(
                name="docker-web",
                target_port=int(docker_runtime_source["port"]),
                published_port=None,
                protocol="http",
                exposure="public" if docker_runtime_source.get("public") else "internal",
                hostname=str(cfg.get("public_host") or cfg.get("domain") or ""),
                path="",
                tls=False,
                enabled=True,
                process="web",
                metadata={
                    "source": "docker-compose" if cfg.get("source_kind") == "compose" else "dockerfile",
                    "source_file": str((cfg.get("docker_source_report") or {}).get("source_file") or ""),
                },
            )
        )
    elif runtime_graph is not None:
        for raw_endpoint in runtime_graph.endpoints:
            endpoint_hostname = str(raw_endpoint.hostname or "").strip()
            # Ready App public DNS is a platform-owned identity derived
            # from the actual Service row. Never let an old revision
            # snapshot, placeholder, or stale endpoint hostname create a
            # Traefik router for a different host.
            if (
                str(getattr(service, "source_kind", "") or "").lower() == "catalog"
                and raw_endpoint.exposure == "public"
                and raw_endpoint.enabled
            ):
                try:
                    from services.serializers import _service_host
                    canonical_host = str(_service_host(service) or "").strip()
                except Exception:
                    canonical_host = ""
                if canonical_host:
                    endpoint_hostname = canonical_host
            endpoint_specs.append(
                EndpointSpec(
                    name=raw_endpoint.name,
                    target_port=raw_endpoint.target_port,
                    published_port=raw_endpoint.published_port,
                    protocol=raw_endpoint.protocol,
                    exposure=raw_endpoint.exposure,
                    hostname=endpoint_hostname,
                    path=raw_endpoint.path,
                    tls=raw_endpoint.tls,
                    enabled=raw_endpoint.enabled,
                    process=raw_endpoint.process,
                    metadata=raw_endpoint.metadata,
                )
            )

    # Older APP revisions can have a web process and a platform default
    # port but no endpoint_snapshot. The native Swarm adapter only receives
    # revision endpoints, so without this compatibility bridge its Swarm
    # Service gets no Traefik labels and is unreachable from outside.
    endpoint_specs = _ensure_legacy_app_public_endpoint(
        endpoint_specs,
        runtime_graph=runtime_graph,
        plan_type=str(
            getattr(getattr(service, "plan", None), "plan_type", "") or ""
        ),
        port=port,
    )

    # Keep catalog executable identity explicit in the runtime options.
    # This is intentionally repeated after Docker-source normalization because
    # the source kind is resolved there, while the renderer receives only the
    # assembled DeploymentConfig. A catalog Dockerfile-owned ENTRYPOINT must
    # never depend on legacy Service/Deploy entry_point fields.
    entry_point = _enforce_catalog_dockerfile_entrypoint_contract(
        cfg,
        runtime_options,
        source_kind=catalog_source_kind,
        dockerfile_text=dockerfile_text,
        entry_point=entry_point,
    )

    if platform == "docker" and docker_runtime_source:
        # Only an explicitly declared command/entrypoint from the Docker
        # source may replace the immutable revision process graph. Never
        # fall back to cfg["start_command"]: it may be stale compatibility
        # data from an older revision and can change the image's PID 1
        # semantics (for example, WordPress's bootstrap wrapper).
        _apply_explicit_docker_source_process_override(
            cfg,
            runtime_options,
            docker_runtime_source,
        )

    networks: list[tuple[str, str]] = []
    if getattr(service, "network", None) is not None and getattr(service.network, "name", None):
        networks.append((service.network.get_docker_network_name(), "overlay"))

    volume_specs = pipeline._volume_specs(deploy_item, platform=platform)
    execution_plan = pipeline._compile_native_plan(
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
        healthcheck_expected_status=expected_status,
        healthcheck_timeout=healthcheck_timeout,
    )

    zip_path = ""
    if getattr(deploy_item, "zip_file", None):
        try:
            zip_path = deploy_item.zip_file.path
        except Exception as exc:
            raise OrchestratorDeploymentError(
                f"Deploy zip file path is invalid: {exc}"
            ) from exc
    if not zip_path or not os.path.isfile(zip_path):
        raise OrchestratorDeploymentError(
            "Deploy has no ZIP file on disk. Upload a package before starting."
        )
    logger.info(
        "Deploy package ready: path=%s size=%s tag=%s name=%s",
        zip_path, os.path.getsize(zip_path),
        _docker_tag_from_deploy(deploy_item.version), container_name,
    )

    if execution_plan is None:
        raise RuntimeUnavailableError(
            "The native Swarm deployment plan could not be compiled.",
            code="native_plan_unavailable",
            details={
                "service_id": str(deploy_item.service_id),
                "deployment_id": str(deploy_item.pk),
                "runtime_backend": "swarm",
                "runtime_graph_present": runtime_graph is not None,
            },
        )
    if execution_plan is None:
        raise RuntimeUnavailableError(
            "Docker Swarm is enabled, but the native deployment plan could not be compiled.",
            code="native_plan_unavailable",
            details={
                "service_id": str(deploy_item.service_id),
                "deployment_id": str(deploy_item.pk),
                "runtime_backend": "swarm",
                "runtime_graph_present": runtime_graph is not None,
            },
        )
    return pipeline._execute_native_swarm_lifecycle(
        deploy_item,
        container_name,
        state_tracker,
        cfg=cfg,
        execution_plan=execution_plan,
        dockerfile_text=dockerfile_text,
        zip_path=zip_path,
        platform=platform,
        resource_limits=resource_limits,
        build_resource_policy=build_resource_policy,
        build_options=build_options,
        runtime_options=runtime_options,
        deployment_lock=deployment_lock,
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
        runtime_version=(cfg.get("runtime_version") or cfg.get("node_version") or cfg.get("php_version")
            or cfg.get("python_version") or cfg.get("django_python_version") or cfg.get("go_version")
            or cfg.get("dotnet_version")),
        package_manager=package_manager,
        working_directory=(cfg.get("working_directory") or cfg.get("working_dir")
            or runtime_options.get("working_directory") or "/app"),
        build_dir=build_dir,
        install_command=install_command,
        build_command=build_command,
        start_command=cfg.get("start_command"),
        frontend=dict(cfg.get("frontend") or {}),
        document_root=cfg.get("document_root") or cfg.get("resolved_paths", {}).get("document_root"),
        static_dir=cfg.get("static_dir") or cfg.get("resolved_paths", {}).get("static_dir"),
        media_dir=cfg.get("media_dir") or cfg.get("resolved_paths", {}).get("media_dir"),
        url_handling=url_handling,
        healthcheck_path=healthcheck_path,
        healthcheck_expected_status=expected_status,
        healthcheck_timeout=healthcheck_timeout,
    )
