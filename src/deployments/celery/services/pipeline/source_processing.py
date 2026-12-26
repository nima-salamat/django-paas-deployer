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
def process_deployment(
    pipeline, deploy_item: Deploy, container_name: str,
    state_tracker: DjangoDeploymentState,
    *,
    task_id: str | None = None,
    activation_callback=None,
    force_rebuild: bool = False,
    deployment_lock=None,
):
    # Revision is now the executable source of truth. Deploy.config remains
    # only the compatibility input used when the revision is first created.
    revision_snapshot = (
        materialize_revision_config(deploy_item.revision)
        if getattr(deploy_item, "revision_id", None)
        else None
    )
    cfg = normalize_profile(
        parse_config(
            revision_snapshot
            if isinstance(revision_snapshot, dict)
            else getattr(deploy_item, "config", None)
        ),
        plan_cpu=getattr(getattr(deploy_item.service, "plan", None), "max_cpu", None),
        plan_ram_mb=getattr(getattr(deploy_item.service, "plan", None), "max_ram", None),
    )
    # Accept both the modern nested config and legacy flat keys.
    build_options = dict(cfg.get("build_options") or {})
    for _k in ("build_command", "install_command", "package_manager", "build_dir", "build_target", "build_args", "build_network", "no_cache", "pull"):
        if _k in cfg and _k not in build_options:
            build_options[_k] = cfg[_k]
    if force_rebuild:
        # A user-requested rebuild must not be satisfied by the existing
        # application-layer cache. Base runtime image resolution remains
        # independently cache-aware.
        build_options["no_cache"] = True
        logger.info(
            "Force rebuild requested for deployment=%s; application Docker layer cache is disabled.",
            deploy_item.pk,
        )
    # Keep the normalized build options in the execution config. Native
    # Swarm execution reconstructs its build options from cfg later; dropping
    # revision_build_files here would make immutable catalog auxiliary files
    # disappear before Image.create() can materialize them.
    cfg["build_options"] = dict(build_options)
    runtime_options = dict(cfg.get("runtime_options") or {})
    plan = getattr(deploy_item.service, "plan", None)
    resource_limits = runtime_limits(plan)
    for legacy_key in ("build_args", "buildargs", "build_target", "build_network", "no_cache", "pull"):
        if legacy_key in cfg and legacy_key not in build_options:
            mapped = {"build_target": "target", "build_network": "network", "no_cache": "no_cache", "pull": "pull", "build_args": "build_args", "buildargs": "build_args"}[legacy_key]
            build_options[mapped] = cfg[legacy_key]

    # Plan controls the execution family; config may only refine a
    # framework within that family (e.g. Laravel on a PHP plan).
    plan_platform = str(getattr(getattr(deploy_item.service, "plan", None), "platform", None) or "docker").lower().strip()
    requested_platform = str(cfg.get("platform") or "").lower().strip()
    platform = plan_platform
    # Normalize framework aliases so Laravel never falls through as plain "php".
    # plan.platform may still be "php" while Deploy.config / detection says laravel.
    _fw = str(cfg.get("framework") or cfg.get("framework_name") or "").lower().strip()
    if platform == "php" and _fw in ("laravel", "lumen", "symfony", "codeigniter"):
        platform = _fw
    if platform == "php" and str(cfg.get("laravel") or "").lower() in ("1", "true", "yes"):
        platform = "laravel"
    # Persist so DockerfileGenerator / _render_php see platform=laravel
    if platform in ("laravel", "lumen", "symfony", "codeigniter"):
        cfg["platform"] = platform
        try:
            # Best-effort: keep Deploy.config in sync for later stages
            if hasattr(deploy_item, "config"):
                import json as _json
                raw_cfg = getattr(deploy_item, "config", None)
                if isinstance(raw_cfg, dict):
                    raw_cfg = {**raw_cfg, "platform": platform}
                    deploy_item.config = raw_cfg
                elif isinstance(raw_cfg, str) and raw_cfg.strip():
                    try:
                        parsed = _json.loads(raw_cfg)
                        if isinstance(parsed, dict):
                            parsed["platform"] = platform
                            deploy_item.config = _json.dumps(parsed)
                    except Exception:
                        pass
        except Exception:
            pass

    # Docker platform is source-driven: a tenant Dockerfile or single-service
    # Compose file is inspected and normalized before any Docker build starts.
    # Never execute docker compose itself and never import host paths from it.
    revision_source_kind = str(
        (revision_snapshot or {}).get("source_kind")
        or getattr(deploy_item.service, "source_kind", "")
        or ""
    ).strip().lower()
    is_catalog_source = revision_source_kind == "catalog"

    docker_source_resolution = None
    if platform == "docker" and getattr(deploy_item, "zip_file", None) and not is_catalog_source:
        inspect_dir = None
        try:
            archive_path = deploy_item.zip_file.path
            from deployments.core.platform_bridge import extract_zip_to_temp
            from deployments.core.docker_source import inspect_docker_source
            inspect_dir, docker_root = extract_zip_to_temp(archive_path)
            docker_source_resolution = inspect_docker_source(
                docker_root,
                environment=dict(cfg.get("env") or cfg.get("environment") or {}),
            )
        except DeploymentValidationError:
            raise
        except Exception as exc:
            raise DeploymentValidationError(
                "Docker source security validation failed.",
                stage="docker_source_validation",
                details={"technical_error": str(exc)},
            ) from exc
        finally:
            if inspect_dir:
                import shutil as _shutil
                _shutil.rmtree(inspect_dir, ignore_errors=True)

        report = docker_source_resolution.report()
        cfg["docker_source_report"] = report
        cfg["docker_source_runtime"] = dict(docker_source_resolution.runtime or {})
        cfg["docker_source_volumes"] = list(docker_source_resolution.volumes or [])
        if docker_source_resolution.blocked:
            raise DeploymentValidationError(
                "The supplied Docker source contains operations that PassDeployer does not allow.",
                stage="docker_source_validation",
                details=report,
            )
        for finding in docker_source_resolution.findings:
            if finding.action == "strip":
                logger.warning(
                    "Docker source policy stripped %s from %s: %s",
                    finding.code, finding.path or "source", finding.message,
                )
            elif finding.action == "warn":
                logger.warning(
                    "Docker source policy warning %s in %s: %s",
                    finding.code, finding.path or "source", finding.message,
                )
        logger.info(
            "Docker source accepted: kind=%s file=%s findings=%d volumes=%d",
            docker_source_resolution.source_kind,
            docker_source_resolution.source_file,
            len(docker_source_resolution.findings),
            len(docker_source_resolution.volumes),
        )
        # Current execution uses the normalized Dockerfile as the sole build
        # input; Compose is only the declarative source for runtime options.
        dockerfile_text = docker_source_resolution.dockerfile_text
        # Catalog revisions are immutable server-owned executable manifests.
        # Their revision build snapshot is authoritative even when the legacy
        # Deploy.zip_file was created before a runtime-artifact fix. Keep the
        # archive for build context, but never let an older archived Dockerfile
        # silently override the revision's Dockerfile.
        revision_build = (
            dict((revision_snapshot or {}).get("build") or {})
            if isinstance((revision_snapshot or {}).get("build"), dict)
            else {}
        )
        catalog_dockerfile = str(
            revision_build.get("dockerfile")
            or (revision_snapshot or {}).get("dockerfile")
            or ""
        )
        build_options = _preserve_revision_build_files(
            build_options,
            revision_snapshot,
        )
        cfg["build_options"] = dict(build_options)

        if (
            str((revision_snapshot or {}).get("source_kind") or "").strip().lower() == "catalog"
            and catalog_dockerfile.strip()
            and catalog_dockerfile != dockerfile_text
        ):
            logger.warning(
                "Catalog revision Dockerfile differs from legacy deploy archive; "
                "using immutable revision Dockerfile for build. deployment=%s service=%s",
                deploy_item.pk,
                deploy_item.service.pk,
            )
            dockerfile_text = catalog_dockerfile
        docker_runtime = docker_source_resolution.runtime or {}
        compose_env = dict(docker_runtime.get("environment") or {})
        explicit_env = dict(cfg.get("env") or cfg.get("environment") or {})
        cfg["environment"] = {**compose_env, **explicit_env}
        cfg["env"] = dict(cfg["environment"])
        source_build_args = dict(docker_runtime.get("build_args") or {})
        if source_build_args:
            cfg["build_options"] = {
                **dict(cfg.get("build_options") or {}),
                "build_args": {
                    **source_build_args,
                    **dict((cfg.get("build_options") or {}).get("build_args") or {}),
                },
            }
        if "read_only" in docker_runtime:
            cfg.setdefault("runtime_options", {})["read_only"] = bool(docker_runtime.get("read_only"))
        if "restart_policy" in docker_runtime:
            cfg.setdefault("runtime_options", {})["restart_policy"] = dict(
                docker_runtime.get("restart_policy") or {}
            )
        if docker_runtime.get("working_directory"):
            cfg["working_directory"] = str(docker_runtime["working_directory"])
        if docker_runtime.get("port"):
            cfg["port"] = int(docker_runtime["port"])
        if docker_runtime.get("public") and docker_runtime.get("port"):
            cfg["docker_source_public"] = True
        command = docker_runtime.get("entrypoint") or docker_runtime.get("command")
        if docker_runtime.get("entrypoint") and docker_runtime.get("command"):
            command = f"{docker_runtime['entrypoint']} {docker_runtime['command']}".strip()
        if command:
            cfg["start_command"] = str(command)
        if docker_runtime.get("healthcheck_path"):
            cfg["healthcheck_path"] = str(docker_runtime["healthcheck_path"])
        if docker_runtime.get("healthcheck_timeout"):
            cfg["healthcheck_timeout"] = float(docker_runtime["healthcheck_timeout"])
        if docker_runtime.get("labels"):
            cfg["labels"] = {
                **dict(docker_runtime.get("labels") or {}),
                **dict(cfg.get("labels") or {}),
            }
        # A Ready App revision remains catalog-owned even though its
        # immutable Dockerfile is temporarily inspected through the generic
        # Docker-source validator. Do not downgrade the execution identity
        # from "catalog" to "dockerfile"; later runtime safeguards depend on
        # the persisted catalog source kind.
        cfg["source_kind"] = (
            "catalog"
            if revision_source_kind == "catalog"
            else docker_source_resolution.source_kind
        )
        cfg.setdefault("build_options", {})["secure_docker_source"] = True
        # Keep the normalized result on the in-memory Deploy compatibility
        # object so volume resolution later in this same execution sees it.
        try:
            raw_cfg = dict(deploy_item.config or {}) if isinstance(deploy_item.config, dict) else {}
            raw_cfg.update({
                "source_kind": docker_source_resolution.source_kind,
                "docker_source_report": report,
                "docker_source_runtime": dict(docker_source_resolution.runtime or {}),
                "docker_source_volumes": list(docker_source_resolution.volumes or []),
            })
            deploy_item.config = raw_cfg
        except Exception:
            pass

    elif platform == "docker" and getattr(deploy_item, "zip_file", None) and is_catalog_source:
        # Ready Apps are server-owned executable artifacts. Their archive is
        # only the transport/build context; the immutable ServiceRevision
        # owns the Dockerfile, auxiliary build files, and runtime identity.
        revision_build = (
            dict((revision_snapshot or {}).get("build") or {})
            if isinstance((revision_snapshot or {}).get("build"), dict)
            else {}
        )
        catalog_dockerfile = str(
            revision_build.get("dockerfile")
            or (revision_snapshot or {}).get("dockerfile")
            or ""
        )
        if not catalog_dockerfile.strip():
            raise DeploymentValidationError(
                "The catalog deployment revision has no Dockerfile.",
                stage="revision",
                code="CATALOG_REVISION_DOCKERFILE_MISSING",
                user_message="The Ready App executable artifact is incomplete. Create a new deployment.",
                details={
                    "deployment_id": str(deploy_item.pk),
                    "service_id": str(deploy_item.service_id),
                    "revision_id": str(getattr(deploy_item, "revision_id", "") or ""),
                    "source_kind": revision_source_kind,
                },
            )
        dockerfile_text = catalog_dockerfile
        build_options = _preserve_revision_build_files(
            build_options,
            revision_snapshot,
        )
        cfg["build_options"] = dict(build_options)
        cfg["source_kind"] = "catalog"
        cfg.setdefault("runtime_options", {})["catalog_managed"] = True
        cfg["runtime_options"]["image_entrypoint_owned"] = bool(
            re.search(
                r"^\s*ENTRYPOINT\s+",
                dockerfile_text,
                flags=re.MULTILINE | re.IGNORECASE,
            )
        )
        cfg.setdefault("build_options", {})["secure_docker_source"] = True
        logger.info(
            "Using immutable catalog runtime artifact: deployment=%s service=%s "
            "revision=%s dockerfile_entrypoint_owned=%s build_files=%d",
            deploy_item.pk,
            deploy_item.service_id,
            getattr(deploy_item, "revision_id", None),
            cfg["runtime_options"]["image_entrypoint_owned"],
            len(dict(build_options.get("revision_build_files") or {})),
        )

    # Explicit config always wins over detector output.
    detected_project_cfg = runtime_options.get("project_cfg") or {}
    build_command = cfg.get("build_command") or detected_project_cfg.get("build_command")
    install_command = cfg.get("install_command") or detected_project_cfg.get("install_command")
    paths_cfg = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    # Resolve legacy nested path configuration once and keep the resolved
    # value on the orchestration config.  Downstream methods receive this
    # same config rather than reaching into a caller's local variables.
    cfg["resolved_paths"] = dict(paths_cfg)
    build_dir = cfg.get("build_dir") or paths_cfg.get("build_dir") or detected_project_cfg.get("build_dir")

    # Validate scoped tenant customizations without disabling the rest of
    # automatic detection. Path/URL overrides are isolated to their
    # corresponding renderer and unsafe/nonexistent project paths fail
    # before Docker build.
    try:
        from deployments.common.config import validate_platform_config
        _platform_report = validate_platform_config(getattr(deploy_item, "config", None), platform)
        for _warning in _platform_report.get("warnings") or []:
            logger.warning("Platform config warning for %s: %s", container_name, _warning)
    except ValueError as exc:
        raise OrchestratorDeploymentError(str(exc)) from exc

    version_overrides = {
        k: cfg[k]
        for k in (
            "python_version", "django_python_version", "node_version",
            "php_version", "go_version", "dotnet_version",
            "nginx_version", "port", "build_dir",
        )
        if cfg.get(k) is not None and str(cfg.get(k)).strip() != ""
    }
    if docker_source_resolution is not None:
        # Secure Docker source inspection above already selected and
        # validated the tenant Dockerfile / Compose build input.
        pass
    elif is_catalog_source:
        # Catalog artifacts were resolved exclusively from the immutable
        # revision above. Never fall back to the legacy Deploy ZIP here:
        # that archive is transport state and may contain a pre-contract
        # Dockerfile from an older deployment.
        pass
    elif str(cfg.get("dockerfile_source") or "").strip().lower() == "archive":
        try:
            archive_path = deploy_item.zip_file.path if getattr(deploy_item, "zip_file", None) else ""
            dockerfile_text = DeploymentHelper.get_dockerfile_from_archive(archive_path)
        except Exception as exc:
            raise DeploymentValidationError(
                "The supplied deployment package has an invalid Dockerfile.",
                details={"technical_error": str(exc)},
                stage="validation",
            ) from exc
    else:
        dockerfile_text = DeploymentHelper.get_dockerfile_text(
            platform, version_overrides=version_overrides or None,
        )
        # Refresh operator mirrors at the final Dockerfile render boundary.
        # Uploaded/archive Dockerfiles deliberately do not receive this flag.
        cfg.setdefault("runtime_options", {})["operator_generated_dockerfile"] = True

    DeploymentValidator.validate_for_deploy(deploy_item, dockerfile_text)

    # A catalog Dockerfile owns its image-level ENTRYPOINT. Legacy Deploy
    # rows may still carry that path in the compatibility entry_point field;
    # never let that stale value replace/duplicate the image bootstrap command.
    # _execute_swarm_deployment receives the already-normalized cfg from
    # _process_deployment; do not reach back into that method's local
    # revision snapshot. cfg/source_kind is the same immutable value here.
    catalog_source_kind = str(
        cfg.get("source_kind")
        or getattr(deploy_item.service, "source_kind", "")
    ).strip().lower()
    if (
        catalog_source_kind == "catalog"
        and re.search(
            r"^\s*ENTRYPOINT\s+",
            dockerfile_text,
            flags=re.MULTILINE | re.IGNORECASE,
        )
    ):
        entry_point = None
        cfg.pop("entry_point", None)
        runtime_options.pop("entry_point", None)
        runtime_options.pop("entrypoint", None)
        cfg["runtime_options"] = runtime_options

    # Native Swarm plans are the sole application runtime path.
    result = pipeline._execute_swarm_deployment(
        deploy_item, container_name, platform, dockerfile_text, state_tracker,
        cfg=cfg, activation_callback=activation_callback,
        task_id=task_id, deployment_lock=deployment_lock,
    )

    return result
