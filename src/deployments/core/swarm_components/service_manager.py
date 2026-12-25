"""Swarm service create/update adapter and SDK specification mapping."""
from __future__ import annotations

import logging
import re
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping

import docker
from django.conf import settings

from deployments.common.exceptions import DeploymentError, FailureCertainty
from deployments.core.routing import public_http_endpoints
from deployments.core.swarm_compiler import (
    _placement_constraints,
    _validate_replicas,
    _validate_service_name,
    compile_compose_service,
)
from deployments.core.swarm_components.task_inspector import SwarmServiceState
from deployments.runtime.execution_contract import (
    RuntimeExecutionContract,
    validate_swarm_contract,
    worker_provenance,
)

logger = logging.getLogger(__name__)


def _is_swarm_deadline_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "deadlineexceeded" in message or "context deadline exceeded" in message

def _external_service_matches(
    service,
    *,
    image_ref: str,
    labels: Mapping[str, Any],
    environment: Mapping[str, Any],
    update_order: str | None = None,
) -> bool:
    """Check whether a timed-out Swarm mutation actually reached the manager."""
    attrs = getattr(service, "attrs", None) or {}
    spec = attrs.get("Spec") or {}
    task_template = spec.get("TaskTemplate") or {}
    container_spec = task_template.get("ContainerSpec") or {}
    actual_image = str(container_spec.get("Image") or "").strip()
    image_matches = (
        actual_image == str(image_ref)
        or actual_image.startswith(str(image_ref) + "@")
    )
    actual_labels = {
        str(key): str(value)
        for key, value in dict(spec.get("Labels") or {}).items()
    }
    labels_match = all(
        actual_labels.get(str(key)) == str(value)
        for key, value in dict(labels or {}).items()
    )
    expected_env = {
        str(key): str(value)
        for key, value in dict(environment or {}).items()
    }
    actual_env = {}
    for item in container_spec.get("Env") or ():
        key, separator, value = str(item).partition("=")
        if separator:
            actual_env[key] = value
    # Docker may inject PATH when the caller does not explicitly set it.
    # Ignore only that daemon-added default; all caller-provided variables
    # must match exactly before we treat an API timeout as a committed update.
    if "PATH" not in expected_env:
        actual_env.pop("PATH", None)
    env_matches = all(
        actual_env.get(key) == value
        for key, value in expected_env.items()
    ) and not (set(actual_env) - set(expected_env) - {"PATH"})
    expected_update_order = str(update_order or "").strip().lower()
    actual_update_order = str(
        ((task_template.get("UpdateConfig") or {}).get("Order") or "")
    ).strip().lower()
    update_order_matches = (
        not expected_update_order
        or actual_update_order == expected_update_order
    )
    return bool(image_matches and labels_match and env_matches and update_order_matches)

class SwarmServiceManager:
    """Apply one normalized service spec using injected runtime boundaries."""


    def __init__(
        self,
        client,
        *,
        assert_active: Callable,
        apply_local_volume_pin: Callable,
        assert_service_owned: Callable,
        cleanup_stopped_task_containers: Callable,
        compile_service: Callable,
        ensure_network: Callable,
        inspect_service: Callable,
        managed_service_labels: Callable,
        prepare_image: Callable,
        service_logs_for_failure: Callable,
        validate_image_artifact: Callable,
        wait_ready: Callable,
    ):
        self.client = client
        self.assert_active = assert_active
        self._apply_local_volume_pin = apply_local_volume_pin
        self._assert_service_owned = assert_service_owned
        self.cleanup_stopped_task_containers = cleanup_stopped_task_containers
        self.compile_service = compile_service
        self.ensure_network = ensure_network
        self.inspect_service = inspect_service
        self._managed_service_labels = managed_service_labels
        self.prepare_image = prepare_image
        self._service_logs_for_failure = service_logs_for_failure
        self._validate_image_artifact = validate_image_artifact
        self.wait_ready = wait_ready
        self._last_apply_operation: dict[str, Any] | None = None


    def _create_kwargs(self, config, *, image_ref: str, compose_spec: dict[str, Any]):
        from deployments.common.runtime_logging import (
            fluentd_log_driver_options,
            runtime_log_ingestion_enabled,
        )
        from docker.types import (
            EndpointSpec,
            Healthcheck,
            Mount,
            NetworkAttachmentConfig,
            Resources,
            RestartPolicy,
            RollbackConfig,
            ServiceMode,
            UpdateConfig,
        )

        name = _validate_service_name(config.name)
        service_doc = compose_spec["services"][name]
        deploy_doc = service_doc["deploy"]
        runtime_options = dict(config.runtime_options or {})
        stored_contract = runtime_options.get("execution_contract")
        contract = (
            RuntimeExecutionContract.from_dict(stored_contract)
            if isinstance(stored_contract, Mapping)
            else RuntimeExecutionContract.from_runtime(
                process_name=str((config.labels or {}).get("process.name") or "web"),
                process_command=getattr(config, "start_command", None),
                process_entrypoint=getattr(config, "entry_point", None),
                runtime_options=runtime_options,
                source_kind=str(runtime_options.get("source_kind") or ""),
                dockerfile=str(getattr(config, "dockerfile_template", "") or ""),
            )
        )

        mounts = [
            Mount(
                target=str(volume.target),
                source=str(volume.source),
                type=str(getattr(volume, "mount_type", "volume") or "volume"),
                read_only=str(getattr(volume, "mode", "rw") or "rw") == "ro",
            )
            for volume in (config.volumes or ())
            if getattr(volume, "source", None) and getattr(volume, "target", None)
        ]
        for tmpfs in service_doc.get("tmpfs") or ():
            if not isinstance(tmpfs, dict):
                continue
            target = str(tmpfs.get("target") or "").strip()
            if not target:
                continue
            mounts.append(
                Mount(
                    target=target,
                    source=None,
                    type="tmpfs",
                    read_only=False,
                    tmpfs_size=tmpfs.get("size"),
                    tmpfs_mode=int(tmpfs.get("mode") or 0o1777),
                )
            )

        # Docker SDK 7.x exposes EndpointSpec but has no docker.types.Port.
        # EndpointSpec accepts the Engine PortConfig dictionaries directly.
        ports = [
            {
                "TargetPort": int(raw["target"]),
                "PublishedPort": int(raw["published"]),
                "Protocol": str(raw["protocol"]),
                "PublishMode": str(raw["mode"]),
            }
            for raw in (service_doc.get("ports") or ())
        ]
        endpoint_spec = EndpointSpec(ports=ports) if ports else None

        limits = deploy_doc.get("resources", {}).get("limits") or {}
        cpu_limit = int(float(limits["cpus"]) * 1_000_000_000) if limits.get("cpus") else None
        memory_limit = None
        if limits.get("memory"):
            memory_limit = int(str(limits["memory"]).rstrip("Mm")) * 1024 * 1024
        resources = Resources(cpu_limit=cpu_limit, mem_limit=memory_limit)

        healthcheck_doc = service_doc.get("healthcheck")
        healthcheck = Healthcheck(**healthcheck_doc) if healthcheck_doc else None

        restart_doc = deploy_doc.get("restart_policy") or {}
        restart_policy = RestartPolicy(
            condition=restart_doc.get("condition"),
            delay=max(0, int(restart_doc.get("delay") or 0)),
            max_attempts=max(0, int(restart_doc.get("max_attempts") or 0)),
            window=max(0, int(restart_doc.get("window") or 0)),
        )
        update_doc = deploy_doc.get("update_config") or {}
        rollback_doc = deploy_doc.get("rollback_config") or {}
        update_config = UpdateConfig(
            parallelism=1,
            order=update_doc.get("order"),
            failure_action=update_doc.get("failure_action"),
            monitor=15_000_000_000,
        )
        rollback_config = RollbackConfig(
            parallelism=1,
            order=rollback_doc.get("order"),
            failure_action=rollback_doc.get("failure_action"),
            monitor=15_000_000_000,
        )

        constraints = self._apply_local_volume_pin(
            config, _placement_constraints(config.runtime_options)
        )

        labels = dict(deploy_doc.get("labels") or {})

        # Ready App manifests use logical service names such as "mariadb" or
        # "postgresql" inside application environment variables. Swarm service
        # names are globally qualified (for example app-<id>-mariadb-mariadb),
        # so expose the logical key as a network alias on the shared overlay.
        application_service = str(labels.get("application.service") or "").strip().lower()
        process_name = str(labels.get("passdeployer.process") or "web").strip().lower()

        validation = validate_swarm_contract(
            contract,
            service_doc=service_doc,
            boundary="swarm_container_spec",
        )
        if not validation["valid"]:
            raise DeploymentError(
                "Swarm ContainerSpec runtime contract mismatch detected before Docker mutation.",
                stage="swarm_validation",
                code="RUNTIME_ENTRYPOINT_CONTRACT_VIOLATION",
                user_message=(
                    "The deployment was stopped because the runtime execution contract "
                    "did not match the Swarm service specification."
                ),
                technical_message=(
                    "Pre-create Swarm contract validation failed: "
                    f"expected={validation['expected']!r}; actual={validation['actual']!r}"
                ),
                certainty="OBSERVED",
                details={
                    **validation,
                    "expected_entrypoint": contract.image_entrypoint,
                    "expected_command": validation["expected"].get("Command"),
                    "expected_args": validation["expected"].get("Args"),
                    "actual_entrypoint": validation["actual"].get("entrypoint"),
                    "actual_command": validation["actual"].get("command"),
                    "actual_args": validation["actual"].get("args"),
                    "service_id": (config.labels or {}).get("service.id"),
                    "deployment_id": (config.labels or {}).get("deployment.id"),
                    "revision_id": (config.labels or {}).get("revision.id"),
                    "release_id": (config.labels or {}).get("release.id"),
                    "process_name": (config.labels or {}).get("process.name"),
                    "runtime_backend": "swarm",
                    **worker_provenance(),
                },
            )

        # Docker SDK service APIs model the Swarm ContainerSpec using
        # command + args. "entrypoint" is NOT a valid top-level keyword for
        # Service.create() or Service.update().
        #
        # Re-check image ENTRYPOINT ownership at the SDK boundary. This is
        # intentionally redundant with compile_compose_service so a stale
        # serialized Compose field can never replace an image-owned
        # ENTRYPOINT with /bin/sh -lc.
        if (
            bool(service_doc.get("entrypoint"))
            and bool(
                runtime_options.get("image_entrypoint_owned")
                or (
                    bool(runtime_options.get("catalog_managed"))
                    and re.search(
                        r"^\s*ENTRYPOINT\s+",
                        str(getattr(config, "dockerfile_template", "") or ""),
                        flags=re.MULTILINE | re.IGNORECASE,
                    )
                )
            )
        ):
            service_doc["entrypoint"] = None

        swarm_command = (
            service_doc.get("entrypoint")
            if service_doc.get("entrypoint") not in (None, "", [])
            else service_doc.get("command")
        )
        swarm_args = service_doc.get("args")

        result = {
            "name": name,
            "command": swarm_command,
            "args": swarm_args,
            "workdir": service_doc.get("working_dir"),
            "read_only": bool(service_doc.get("read_only")),
            "healthcheck": healthcheck,
            "env": service_doc.get("environment") or [],
            "labels": labels,
            "container_labels": labels,
            "mode": ServiceMode(mode="replicated", replicas=int(deploy_doc.get("replicas") or 0)),
            "networks": [
                NetworkAttachmentConfig(
                    target=str(network_name),
                    aliases=list(dict.fromkeys([
                        *list(
                            getattr(
                                next((item for item in (config.networks or ()) if str(item.name) == str(network_name)), None),
                                "aliases",
                                (),
                            ) or ()
                        ),
                        *([str(application_service)] if application_service and str(network_name) != "proxy_net" else []),
                    ])),
                )
                for network_name in (service_doc.get("networks") or [])
            ],
            "mounts": mounts,
            "resources": resources,
            "restart_policy": restart_policy,
            "update_config": update_config,
            "rollback_config": rollback_config,
            "endpoint_spec": endpoint_spec,
            "constraints": constraints,
        }
        if runtime_log_ingestion_enabled():
            result["log_driver"] = "fluentd"
            result["log_driver_options"] = fluentd_log_driver_options()
        return result

    def apply_external_image_service(
        self,
        *,
        name: str,
        image_ref: str,
        environment: dict[str, Any] | None = None,
        command: Any = None,
        networks: Iterable[str] = (),
        volumes: Iterable[dict[str, Any]] = (),
        target_port: int | None = None,
        published_port: int | None = None,
        protocol: str = "tcp",
        resources: dict[str, Any] | None = None,
        labels: dict[str, str] | None = None,
        placement_constraints: Iterable[str] = (),
        healthcheck: dict[str, Any] | None = None,
        replicas: int = 1,
        update_order: str = "stop-first",
    ) -> SwarmServiceState:
        """Run a prebuilt stateful image as a managed Swarm Service.

        External database images share one persistent data directory with their
        replacement task. Use stop-first by default so the old task releases
        that directory before Swarm starts the replacement; start-first can
        launch two mongod/mysqld processes against the same volume and lock the
        database data path.
        """
        replicas = _validate_replicas(replicas)
        update_order = str(update_order or "stop-first").strip().lower()
        if update_order not in {"stop-first", "start-first"}:
            raise DeploymentError(
                "Swarm update order must be stop-first or start-first.",
                stage="swarm_validation",
                code="SWARM_UPDATE_ORDER_INVALID",
                details={"update_order": update_order},
            )
        from types import SimpleNamespace

        normalized_labels = {
            str(key): str(value) for key, value in (labels or {}).items()
        }
        expected_service_id = str(
            normalized_labels.get("passdeployer.service")
            or normalized_labels.get("service.id")
            or normalized_labels.get("io.passdeployer.service")
            or ""
        ).strip()
        if not expected_service_id:
            raise DeploymentError(
                "External-image Swarm services require a service ownership label.",
                stage="swarm_ownership",
                code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
            )

        network_specs = [
            SimpleNamespace(name=str(network), driver="overlay", internal=None, attachable=True)
            for network in networks
            if str(network).strip()
        ]
        volume_specs = [
            SimpleNamespace(
                source=str(item.get("source") or item.get("name") or ""),
                target=str(item.get("target") or item.get("bind") or ""),
                mode=str(item.get("mode") or "rw"),
                mount_type="bind" if str(item.get("source") or item.get("name") or "").startswith("/") else "volume",
            )
            for item in (volumes or ())
            if isinstance(item, dict)
            and (item.get("source") or item.get("name"))
            and (item.get("target") or item.get("bind"))
        ]
        endpoint_specs = []
        if target_port:
            endpoint_specs.append(
                SimpleNamespace(
                    name="database",
                    target_port=int(target_port),
                    published_port=int(published_port) if published_port else None,
                    protocol=str(protocol or "tcp").lower(),
                    exposure="public" if published_port else "internal",
                    hostname="",
                    path="",
                    tls=False,
                    enabled=True,
                    process=None,
                    metadata={},
                )
            )
        config = SimpleNamespace(
            name=_validate_service_name(name),
            tag="external",
            image_ref=image_ref,
            environment={str(k): str(v) for k, v in (environment or {}).items()},
            start_command=command,
            entry_point=None,
            working_directory="/",
            read_only=False,
            resource_limits=dict(resources or {}),
            runtime_options={
                "placement_constraints": [str(item) for item in (placement_constraints or ())],
                "healthcheck": dict(healthcheck or {}),
            },
            networks=network_specs,
            volumes=volume_specs,
            endpoints=endpoint_specs,
            labels=normalized_labels,
            public_host=None,
            health_timeout=180,
            process=None,
        )
        self.assert_active()
        for network in network_specs:
            self.ensure_network(network.name, attachable=True, internal=getattr(network, "internal", None))
        if endpoint_specs and any(
            endpoint.protocol in {"http", "https", "ws"} and endpoint.exposure == "public"
            for endpoint in endpoint_specs
        ):
            self.ensure_network("proxy_net", attachable=True)

        spec = self.compile_service(config, image_ref=image_ref, replicas=replicas)
        service_name = _validate_service_name(name)
        # Database images use named persistent volumes and must never run
        # overlapping old/new tasks against the same on-disk database path.
        spec["services"][service_name]["deploy"]["update_config"]["order"] = update_order
        constraints = self._apply_local_volume_pin(
            config,
            _placement_constraints(config.runtime_options),
        )
        spec["services"][service_name]["deploy"]["placement"]["constraints"] = constraints
        kwargs = self._create_kwargs(
            config,
            image_ref=image_ref,
            compose_spec=spec,
        )

        operation = {
            "name": service_name,
            "preexisting": False,
            "mutation_started": False,
            "mutation_succeeded": False,
            "operation": "external_image_service",
        }

        try:
            try:
                service = self.client.services.get(service_name)
            except docker.errors.NotFound:
                service = None

            if service is None:
                operation["mutation_started"] = True
                try:
                    # The deterministic name is part of the resource identity and
                    # must be passed on CREATE as well as UPDATE/inspection paths.
                    service = self.client.services.create(image_ref, **kwargs)
                    operation["mutation_succeeded"] = True
                except docker.errors.APIError as exc:
                    # A manager timeout can be returned after the service was
                    # created. Read the deterministic name before retrying or
                    # treating the deploy as failed.
                    try:
                        service = self.client.services.get(service_name)
                        service.reload()
                    except docker.errors.NotFound:
                        raise DeploymentError(
                            f"Unable to create Swarm service {service_name!r}: {exc}",
                            stage="swarm_create",
                            code="SWARM_SERVICE_CREATE_FAILED",
                            recoverable=True,
                            details={
                                "service": service_name,
                                "manager_deadline_exceeded": _is_swarm_deadline_error(exc),
                            },
                        ) from exc
                    if not _external_service_matches(
                        service,
                        image_ref=image_ref,
                        labels=normalized_labels,
                        environment=config.environment,
                        update_order=update_order,
                    ):
                        raise DeploymentError(
                            f"Unable to create Swarm service {service_name!r}: {exc}",
                            stage="swarm_create",
                            code="SWARM_SERVICE_CREATE_FAILED",
                            recoverable=True,
                            details={
                                "service": service_name,
                                "manager_deadline_exceeded": _is_swarm_deadline_error(exc),
                                "observed_spec_matches": False,
                            },
                        ) from exc
                    operation["mutation_succeeded"] = True
                service.reload()
            else:
                operation["preexisting"] = True
                service.reload()
                self._assert_service_owned(service, service_id=expected_service_id)
                update_kwargs = {
                    key: value for key, value in kwargs.items() if key != "name"
                }
                operation["mutation_started"] = True
                try:
                    service.update(image=image_ref, **update_kwargs)
                    operation["mutation_succeeded"] = True
                except docker.errors.APIError as exc:
                    try:
                        service.reload()
                    except docker.errors.DockerException:
                        logger.warning(
                            "Could not inspect Swarm service %s after update API error.",
                            service_name,
                            exc_info=True,
                        )
                    if _external_service_matches(
                        service,
                        image_ref=image_ref,
                        labels=normalized_labels,
                        environment=config.environment,
                        update_order=update_order,
                    ):
                        # Swarm accepted the update but the manager response
                        # timed out. Do not send a duplicate update.
                        operation["mutation_succeeded"] = True
                        logger.warning(
                            "Swarm update for %s returned an API error after the desired spec was committed.",
                            service_name,
                        )
                    elif _is_swarm_deadline_error(exc):
                        # Bounded retry: re-read ownership/spec, then retry
                        # once only when the manager has not applied our input.
                        time.sleep(1.0)
                        service = self.client.services.get(service_name)
                        service.reload()
                        self._assert_service_owned(
                            service,
                            service_id=expected_service_id,
                        )
                        try:
                            service.update(image=image_ref, **update_kwargs)
                            operation["mutation_succeeded"] = True
                        except docker.errors.APIError as retry_exc:
                            try:
                                service.reload()
                            except docker.errors.DockerException:
                                pass
                            if _external_service_matches(
                                service,
                                image_ref=image_ref,
                                labels=normalized_labels,
                                environment=config.environment,
                                update_order=update_order,
                            ):
                                operation["mutation_succeeded"] = True
                            else:
                                raise DeploymentError(
                                    f"Unable to update Swarm service {service_name!r}: {retry_exc}",
                                    stage="swarm_update",
                                    code="SWARM_SERVICE_UPDATE_FAILED",
                                    recoverable=True,
                                    details={
                                        "service": service_name,
                                        "manager_deadline_exceeded": True,
                                        "update_attempts": 2,
                                        "observed_spec_matches": False,
                                    },
                                ) from retry_exc
                    else:
                        observed = self.inspect_service(service_name)
                        raise DeploymentError(
                            f"Unable to update Swarm service {service_name!r}: {exc}",
                            stage="swarm_update",
                            code="SWARM_SERVICE_UPDATE_FAILED",
                            recoverable=True,
                            details={
                                "service": service_name,
                                "manager_deadline_exceeded": False,
                                "update_attempts": 1,
                                "observed_image": getattr(observed, "service_image", None),
                                "observed_update_state": getattr(observed, "update_state", None),
                                "observed_update_message": getattr(observed, "update_message", None),
                            },
                        ) from exc

            service.reload()
            observed = self.inspect_service(service_name)
            if observed is not None and observed.update_state in {
                "rollback_started",
                "rollback_paused",
                "rollback_completed",
            }:
                service_logs = self._service_logs_for_failure(service_name)
                technical = (
                    f"Swarm service {service_name!r} was already rolled back before readiness. "
                    f"update_state={observed.update_state!r}; "
                    f"update_message={observed.update_message or ''!r}; "
                    f"service_logs={service_logs[-12000:]}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_UPDATE_ROLLED_BACK",
                    user_message="The Swarm service failed to start the new application version and was rolled back.",
                    technical_message=technical,
                    details={
                        "service": service_name,
                        "update_state": observed.update_state,
                        "update_message": observed.update_message,
                        "expected_image": image_ref,
                        "service_image": observed.service_image,
                        "service_logs": service_logs[-12000:],
                    },
                )
            expected_image = observed.service_image if observed is not None else image_ref
        except DeploymentError:
            raise
        except docker.errors.APIError as exc:
            raise DeploymentError(
                f"Unable to update Swarm service {service_name!r}: {exc}",
                stage="swarm_update",
                code="SWARM_SERVICE_UPDATE_FAILED",
                recoverable=True,
                details={
                    "service": service_name,
                    "manager_deadline_exceeded": _is_swarm_deadline_error(exc),
                },
            ) from exc
        finally:
            self._last_apply_operation = dict(operation)

        state = self.wait_ready(
            service_name,
            timeout=180,
            expected_image=expected_image,
        )
        self.cleanup_stopped_task_containers(expected_service_id)
        return state




    def apply(self, config, *, image_ref: str, replicas: int = 1, operation_key: str | None = None, prepared_image_ref: str | None = None, cancel_check: Callable[[], bool] | None = None, wait_for_ready: bool = True) -> SwarmServiceState:
        replicas = _validate_replicas(replicas)
        if cancel_check is not None and cancel_check():
            raise DeploymentError("Swarm apply was cancelled before runtime mutation.", stage="swarm_apply", code="SWARM_OPERATION_CANCELLED", user_message="Deployment was cancelled.")
        self.assert_active()
        local_artifact_ref = str(image_ref)
        image_ref = prepared_image_ref or self.prepare_image(image_ref, config.name, config.tag)
        runtime_options = dict(config.runtime_options or {})
        stored_contract = runtime_options.get("execution_contract")
        contract = (
            RuntimeExecutionContract.from_dict(stored_contract)
            if isinstance(stored_contract, Mapping)
            else RuntimeExecutionContract.from_runtime(
                process_name=str((config.labels or {}).get("process.name") or "web"),
                process_command=getattr(config, "start_command", None),
                process_entrypoint=getattr(config, "entry_point", None),
                runtime_options=runtime_options,
                source_kind=str(runtime_options.get("source_kind") or ""),
                dockerfile=str(getattr(config, "dockerfile_template", "") or ""),
            )
        )
        artifact_diagnostics = self._validate_image_artifact(
            local_artifact_ref,
            contract=contract,
            provenance={
                **worker_provenance(),
                "deployment_id": (config.labels or {}).get("deployment.id"),
                "service_id": (config.labels or {}).get("service.id"),
                "revision_id": (config.labels or {}).get("revision.id"),
                "release_id": (config.labels or {}).get("release.id"),
                "process_name": contract.process_name,
                "runtime_backend": "swarm",
            },
        )
        runtime_options["artifact_preflight"] = artifact_diagnostics
        config = __import__("dataclasses").replace(
            config,
            runtime_options=runtime_options,
        )
        for network in config.networks or ():
            self.ensure_network(network.name, attachable=True, internal=getattr(network, "internal", None))
        if public_http_endpoints(config):
            self.ensure_network("proxy_net", attachable=True)
        spec = self.compile_service(config, image_ref=image_ref, replicas=replicas)
        name = _validate_service_name(config.name)
        spec["services"][name]["deploy"]["placement"]["constraints"] = (
            self._apply_local_volume_pin(
                config, _placement_constraints(config.runtime_options)
            )
        )
        kwargs = self._create_kwargs(config, image_ref=image_ref, compose_spec=spec)

        # Native runtime execution must provision registry-backed named
        # volumes before asking Swarm to create/update a service. Otherwise
        # Docker may auto-create an unlabelled local volume, leaving storage
        # outside the platform's ownership contract.
        service_id = str((config.labels or {}).get("service.id") or "").strip()
        if config.volumes:
            from deployments.core.volumes import VolumeMountManager
            VolumeMountManager().prepare(
                config.volumes,
                service_id=service_id or None,
                application_id=str((config.labels or {}).get("application.id") or "") or None,
                deployment_id=str((config.labels or {}).get("deployment.id") or "") or None,
            )
        operation = {
            "name": name,
            "preexisting": False,
            "mutation_started": False,
            "mutation_succeeded": False,
            "operation_key": str(operation_key or ""),
        }
        expected_image = None
        try:
            service = self.client.services.get(name)
            operation["preexisting"] = True
            service.reload()
            self._assert_service_owned(
                service,
                service_id=str((config.labels or {}).get("service.id") or ""),
            )
            existing_labels = self._managed_service_labels(service)
            if (
                operation_key
                and existing_labels.get("operation.key") == str(operation_key)
            ):
                operation["idempotent_replay"] = True
                current = self.inspect_service(name)
                if current is not None:
                    return current
            operation["mutation_started"] = True
            # Deploy versions are intentionally stable compatibility tags (for
            # example "1.00").  When an existing Swarm service is updated with
            # the same tag, force a new task generation so the manager resolves
            # the freshly-built artifact instead of retaining the previous task
            # generation associated with that tag.
            task_template = (
                (service.attrs or {}).get("Spec", {}).get("TaskTemplate", {})
                if isinstance(getattr(service, "attrs", None), dict)
                else {}
            )
            try:
                current_force_update = int(task_template.get("ForceUpdate") or 0)
            except (TypeError, ValueError):
                current_force_update = 0
            update_kwargs = {
                key: value for key, value in kwargs.items() if key != "name"
            }
            update_kwargs["force_update"] = current_force_update + 1
            service.update(
                image=image_ref,
                **update_kwargs,
            )
            operation["mutation_succeeded"] = True
            service.reload()
            observed = self.inspect_service(name)
            if observed is not None and observed.update_state in {
                "rollback_started",
                "rollback_paused",
                "rollback_completed",
            }:
                service_logs = self._service_logs_for_failure(name)
                technical = (
                    f"Swarm service {name!r} was already rolled back before readiness. "
                    f"update_state={observed.update_state!r}; "
                    f"update_message={observed.update_message or ''!r}; "
                    f"service_logs={service_logs[-12000:]}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_UPDATE_ROLLED_BACK",
                    user_message="The Swarm service failed to start the new application version and was rolled back.",
                    technical_message=technical,
                    details={
                        "service": name,
                        "update_state": observed.update_state,
                        "update_message": observed.update_message,
                        "expected_image": image_ref,
                        "service_image": observed.service_image,
                        "service_logs": service_logs[-12000:],
                    },
                )
            expected_image = observed.service_image if observed is not None else image_ref
        except docker.errors.NotFound:
            operation["mutation_started"] = True
            try:
                service = self.client.services.create(image_ref, **kwargs)
                operation["mutation_succeeded"] = True
                service.reload()
                observed = self.inspect_service(name)
                expected_image = observed.service_image if observed is not None else image_ref
            except docker.errors.APIError as exc:
                raise DeploymentError(
                    f"Unable to create Swarm service {name!r}: {exc}",
                    stage="swarm_create",
                    code="SWARM_SERVICE_CREATE_FAILED",
                    details={"service": name, "compose": spec},
                    recoverable=True,
                ) from exc
        except docker.errors.APIError as exc:
            raise DeploymentError(
                f"Unable to update Swarm service {name!r}: {exc}",
                stage="swarm_update",
                code="SWARM_SERVICE_UPDATE_FAILED",
                details={"service": name, "compose": spec},
                recoverable=True,
            ) from exc
        finally:
            self._last_apply_operation = dict(operation)

        # Starting a Swarm task includes image distribution, volume/network
        # attachment and container startup. This is a different clock from the
        # application healthcheck and must not be cut off at 60s simply because
        # health_timeout is 60s.
        if not wait_for_ready:
            return self.inspect_service(name) or SwarmServiceState(
                name=name,
                service_id=None,
                replicas_desired=replicas,
                replicas_running=0,
                tasks=(),
                service_image=expected_image or image_ref,
            )
        startup_timeout = max(
            180.0,
            float(getattr(config, "start_timeout", 45) or 45),
            float(getattr(config, "health_timeout", 60) or 60),
        )
        state = self.wait_ready(
            name,
            timeout=startup_timeout,
            expected_image=expected_image,
            cancel_check=cancel_check,
            expected_runtime_contract=contract,
            provenance=dict(runtime_options.get("deployment_provenance") or {
                **worker_provenance(),
                "deployment_id": (config.labels or {}).get("deployment.id"),
                "service_id": (config.labels or {}).get("service.id"),
                "revision_id": (config.labels or {}).get("revision.id"),
                "release_id": (config.labels or {}).get("release.id"),
                "runtime_backend": "swarm",
                "process_name": contract.process_name,
            }),
        )
        service_id = str((config.labels or {}).get("service.id") or "").strip()
        if service_id:
            self.cleanup_stopped_task_containers(service_id)
        return state
