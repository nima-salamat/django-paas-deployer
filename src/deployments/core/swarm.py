"""Docker Swarm runtime backend for PassDeployer.

Dockerfiles remain build inputs. Runtime execution is driven by a
Compose/Stack-shaped specification applied through the Docker Engine API.
The supported replica states are 0 (stopped) and 1-8 (running).
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping
import shlex

import docker
import yaml
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from deployments.common.docker_identity import canonical_remote_image_ref, canonical_swarm_service_name
from deployments.common.exceptions import (
    DeploymentError,
    FailureCertainty,
    FailureDomain,
    Retryability,
)
from deployments.core.manager.client_manager import get_docker_client
from deployments.core.routing import public_http_endpoints, resolve_public_host
from deployments.runtime.execution_contract import (
    RuntimeExecutionContract,
    validate_swarm_contract,
    worker_provenance,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SwarmTaskState:
    task_id: str
    desired_state: str
    state: str
    node_id: str | None
    node_name: str | None
    error: str
    message: str
    image: str | None = None
    container_id: str | None = None
    status_timestamp: str | None = None
    health_status: str | None = None
    exit_code: int | None = None
    memory_limit_bytes: int | None = None
    nano_cpus: int | None = None


@dataclass(frozen=True)
class SwarmServiceState:
    name: str
    service_id: str | None
    replicas_desired: int
    replicas_running: int
    tasks: tuple[SwarmTaskState, ...]
    labels: Mapping[str, str] = field(default_factory=dict)
    service_image: str | None = None
    update_state: str | None = None
    update_message: str | None = None
    restart_condition: str | None = None
    restart_max_attempts: int | None = None
    healthcheck_configured: bool = False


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


def _registry() -> str:
    return str(
        getattr(settings, "SWARM_IMAGE_REGISTRY", "")
        or os.environ.get("SWARM_IMAGE_REGISTRY", "")
    ).strip().rstrip("/")


def _namespace() -> str:
    value = str(
        getattr(settings, "SWARM_IMAGE_NAMESPACE", "")
        or os.environ.get("SWARM_IMAGE_NAMESPACE", "passdeployer")
    ).strip().strip("/")
    return value or "passdeployer"


def _service_image_name(service_name: str, tag: str) -> str:
    return canonical_remote_image_ref(
        service_name,
        tag,
        registry=_registry(),
        namespace=_namespace(),
    )


def _validate_service_name(name: str) -> str:
    return canonical_swarm_service_name(name)


def _validate_replicas(value: Any) -> int:
    try:
        replicas = int(value)
    except (TypeError, ValueError) as exc:
        raise DeploymentError(
            "Swarm replicas must be an integer.",
            stage="swarm_validation",
            code="SWARM_INVALID_REPLICA_COUNT",
        ) from exc
    if not 0 <= replicas <= 8:
        raise DeploymentError(
            "PassDeployer currently supports between 0 and 8 replicas per Swarm service.",
            stage="swarm_validation",
            code="SWARM_REPLICA_COUNT_UNSUPPORTED",
            user_message="This installation supports up to 8 running replicas per service.",
        )
    return replicas


def _env_list(environment: dict[str, Any] | None) -> list[str]:
    return [f"{key}={value}" for key, value in sorted((environment or {}).items())]


def _uses_gunicorn_runtime(contract: RuntimeExecutionContract) -> bool:
    """Detect Gunicorn in the effective executable contract, including shell commands."""
    candidates = (
        *contract.image_entrypoint,
        *contract.image_cmd,
        *(contract.command or ()),
        *contract.args,
    )
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])gunicorn(?=$|[\s;&|])", re.IGNORECASE)
    return any(pattern.search(str(item)) for item in candidates)


def _command(value: Any) -> list[str] | None:
    if value in (None, "", []):
        return None
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return ["/bin/sh", "-lc", str(value)]


def _args(value: Any) -> list[str] | None:
    """Tokenize an effective command for use as Swarm Args to an image ENTRYPOINT."""
    if value in (None, "", []):
        return None
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    import shlex
    return shlex.split(str(value))


def _mount_strings(volume_specs: Iterable[Any]) -> list[str]:
    mounts: list[str] = []
    for volume in volume_specs or ():
        source = str(getattr(volume, "source", "") or "")
        target = str(getattr(volume, "target", "") or "")
        if source and target:
            mode = str(getattr(volume, "mode", "rw") or "rw")
            mounts.append(f"{source}:{target}:{mode}")
    return mounts


def _resource_spec(resource_limits: dict[str, Any] | None) -> dict[str, Any]:
    values = dict(resource_limits or {})
    limits: dict[str, Any] = {}
    if values.get("cpu") not in (None, ""):
        limits["cpus"] = str(values["cpu"])
    if values.get("memory_mb") not in (None, ""):
        limits["memory"] = f"{int(values['memory_mb'])}M"
    return limits


def _placement_constraints(runtime_options: dict[str, Any] | None) -> list[str]:
    raw = dict(runtime_options or {}).get("placement_constraints") or []
    if not isinstance(raw, (list, tuple)):
        raise DeploymentError(
            "placement_constraints must be a list.",
            stage="swarm_validation",
            code="SWARM_INVALID_PLACEMENT",
        )
    pattern = re.compile(
        r"^(?:node\.(?:id|hostname|role|platform\.(?:os|arch))|"
        r"node\.labels\.[A-Za-z0-9_.-]+)\s+(?:==|!=)\s+"
        r"[A-Za-z0-9_.:/@=-]+$"
    )
    result: list[str] = []
    for item in raw:
        value = str(item).strip()
        if value and not pattern.fullmatch(value):
            raise DeploymentError(
                f"Unsupported Swarm placement constraint: {value!r}",
                stage="swarm_validation",
                code="SWARM_INVALID_PLACEMENT",
                user_message="The requested node placement constraint is not allowed.",
            )
        if value:
            result.append(value)
    return result





def _duration_seconds(value: Any, default: float = 0.0) -> float:
    if value in (None, ""):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    units = (
        ("ms", 0.001),
        ("us", 0.000001),
        ("ns", 0.000000001),
        ("m", 60.0),
        ("h", 3600.0),
        ("s", 1.0),
    )
    for suffix, multiplier in units:
        if text.endswith(suffix):
            return float(text[:-len(suffix)]) * multiplier
    return float(text)


def _healthcheck_spec(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize the process healthcheck to Docker Engine units."""
    raw = dict(raw or {})
    if raw.get("disable"):
        return {"test": ["NONE"]}
    if not raw:
        return None
    test = raw.get("test") or raw.get("cmd") or raw.get("command")
    if not test:
        return None
    interval = _duration_seconds(raw.get("interval", 5), 5.0)
    timeout = _duration_seconds(raw.get("timeout", 3), 3.0)
    start_period = _duration_seconds(raw.get("start_period", raw.get("start-period", 0)), 0.0)
    retries = int(raw.get("retries", 3) or 0)
    if isinstance(test, str):
        test = ["CMD-SHELL", test]
    else:
        test = [str(item) for item in test]
    return {
        "test": test,
        "interval": int(max(0, interval) * 1_000_000_000),
        "timeout": int(max(0, timeout) * 1_000_000_000),
        "retries": max(0, retries),
        "start_period": int(max(0, start_period) * 1_000_000_000),
    }


def _service_labels(config) -> dict[str, str]:
    labels = {
        "managed-by": "django-paas-deployer",
        "passdeployer.service": str(config.labels.get("service.id") or ""),
        "passdeployer.deployment": str(config.labels.get("deployment.id") or ""),
        "passdeployer.process": str(config.labels.get("process.name") or "web"),
        "release.id": str(config.labels.get("release.id") or ""),
        "revision.id": str(config.labels.get("revision.id") or ""),
    }
    labels.update({str(k): str(v) for k, v in (config.labels or {}).items()})

    for endpoint in public_http_endpoints(config):
        router = re.sub(
            r"[^a-z0-9-]",
            "-",
            f"{config.name}-{endpoint.name}".lower(),
        ).strip("-")[:50]
        tick = chr(96)
        host = resolve_public_host(config, endpoint)
        rule = f"Host({tick}{host}{tick})" if host else ""
        if endpoint.path:
            path_rule = f"PathPrefix({tick}{endpoint.path}{tick})"
            rule = f"{rule} && {path_rule}" if rule else path_rule
        labels["traefik.enable"] = "true"
        labels["traefik.swarm.network"] = "proxy_net"
        if rule:
            labels[f"traefik.http.routers.{router}.rule"] = rule
        middleware = f"{router}-https"
        labels[f"traefik.http.middlewares.{middleware}.headers.customrequestheaders.X-Forwarded-Proto"] = "https"
        labels[f"traefik.http.routers.{router}.entrypoints"] = "web"
        labels[f"traefik.http.routers.{router}.middlewares"] = middleware
        labels[f"traefik.http.routers.{router}.service"] = router
        labels[f"traefik.http.services.{router}.loadbalancer.server.port"] = str(endpoint.target_port)
    return labels


def compile_compose_service(config, *, image_ref: str, replicas: int = 1) -> dict[str, Any]:
    """Compile DeploymentConfig to a Compose/Stack-shaped service spec."""
    replicas = _validate_replicas(replicas)
    name = _validate_service_name(config.name)
    runtime_options = dict(config.runtime_options or {})
    healthcheck = _healthcheck_spec(runtime_options.get("healthcheck"))

    network_names = [str(network.name) for network in (config.networks or ())]
    if public_http_endpoints(config) and "proxy_net" not in network_names:
        network_names.append("proxy_net")

    runtime_options = dict(config.runtime_options or {})
    contract = RuntimeExecutionContract.from_runtime(
        process_name=str((config.labels or {}).get("process.name") or "web"),
        process_command=getattr(config, "start_command", None),
        process_entrypoint=getattr(config, "entry_point", None),
        runtime_options=runtime_options,
        source_kind=str(runtime_options.get("source_kind") or ""),
        dockerfile=str(getattr(config, "dockerfile_template", "") or ""),
    )
    runtime_options["execution_contract"] = contract.as_dict()
    runtime_options["execution_contract_hashes"] = {
        **dict(runtime_options.get("execution_contract_hashes") or {}),
        "revision_contract_hash": contract.contract_hash(),
        "compiled_swarm_contract_hash": contract.fingerprint(
            boundary="swarm_compile",
            image_ref=image_ref,
        ),
    }
    catalog_managed = bool(runtime_options.get("catalog_managed"))
    image_entrypoint_owned = contract.entrypoint_source == "IMAGE"

    # Give every managed Swarm container a writable XDG runtime directory.
    # Gunicorn 25.1+ creates its control socket there by default, but user
    # Dockerfiles may launch Gunicorn through an entrypoint script that cannot
    # be detected from the stored command contract. /tmp is mounted as tmpfs
    # below for every service, so this fallback also covers those wrapped starts.
    runtime_environment = {
        str(key): str(value)
        for key, value in dict(config.environment or {}).items()
    }
    if not str(runtime_environment.get("XDG_RUNTIME_DIR") or "").strip():
        runtime_environment["XDG_RUNTIME_DIR"] = "/tmp"

    service = {
        "image": image_ref,
        "command": list(contract.command) if contract.command is not None else None,
        "args": list(contract.args) if contract.args else None,
        # Runtime executable semantics are represented by the canonical Swarm
        # Command + Args contract. The intermediate Compose entrypoint field
        # must never resurrect a stale compatibility override.
        "entrypoint": None,
        "working_dir": config.working_directory or "/app",
        "read_only": bool(config.read_only),
        "environment": _env_list(runtime_environment),
        "healthcheck": healthcheck,
        "networks": network_names,
        "volumes": _mount_strings(config.volumes),
        "deploy": {
            "replicas": replicas,
            "restart_policy": {
                "condition": "on-failure",
                "delay": 5_000_000_000,
                "max_attempts": 5,
                "window": 60_000_000_000,
            },
            "update_config": {
                "parallelism": 1,
                "order": "start-first",
                "failure_action": "rollback",
                "monitor": "15s",
            },
            "rollback_config": {
                "parallelism": 1,
                "order": "stop-first",
                "failure_action": "pause",
                "monitor": "15s",
            },
            "resources": {"limits": _resource_spec(config.resource_limits)},
            "placement": {
                "constraints": _placement_constraints(runtime_options)
            },
            "labels": _service_labels(config),
        },
    }

    # Keep upload/scratch paths writable and outside the container layer.
    # PHP uploads create a temporary file (normally under /tmp) before WordPress
    # can move it into wp-content/uploads. Keep these paths available for both
    # writable and read-only root filesystems.
    service["tmpfs"] = [
        {"target": "/tmp", "size": 64 * 1024 * 1024, "mode": 0o1777},
        {"target": "/var/tmp", "size": 32 * 1024 * 1024, "mode": 0o1777},
    ]

    # Do not mask /run for every service. Some database images create required
    # runtime directories in the image itself; MariaDB's official entrypoint,
    # for example, expects /run/mysqld to exist before it changes ownership.
    # A tmpfs mounted at /run hides that directory and makes the entrypoint exit
    # before the server starts. Preserve the previous read-only-only behavior:
    # provide writable /run when a read-only root filesystem explicitly needs it.
    if bool(config.read_only):
        service["tmpfs"].append(
            {"target": "/run", "size": 16 * 1024 * 1024, "mode": 0o1777}
        )

    ports = []
    for endpoint in config.endpoints or ():
        if (
            endpoint.enabled
            and endpoint.exposure == "public"
            and endpoint.protocol in {"tcp", "udp"}
            and endpoint.published_port is not None
        ):
            ports.append(
                {
                    "target": int(endpoint.target_port),
                    "published": int(endpoint.published_port),
                    "protocol": endpoint.protocol,
                    "mode": "ingress",
                }
            )
    service["deploy"]["labels"].update({
        "passdeployer.runtime.contract_version": contract.contract_version,
        "passdeployer.runtime.entrypoint_source": contract.entrypoint_source,
        "passdeployer.runtime.contract_hash": contract.fingerprint(
            boundary="swarm_compile",
            image_ref=image_ref,
        ),
    })

    if ports:
        service["ports"] = ports

    validation = validate_swarm_contract(
        contract,
        service_doc=service,
        boundary="swarm_container_spec",
    )
    if not validation["valid"]:
        raise DeploymentError(
            "Compiled Swarm ContainerSpec violates the canonical runtime execution contract.",
            stage="swarm_validation",
            code="RUNTIME_ENTRYPOINT_CONTRACT_VIOLATION",
            user_message=(
                "The deployment was stopped because the runtime execution contract "
                "could not be represented safely in Docker Swarm."
            ),
            technical_message=(
                "Swarm ContainerSpec runtime contract mismatch: "
                f"expected={validation['expected']!r}; actual={validation['actual']!r}"
            ),
            certainty=FailureCertainty.OBSERVED,
            failure_domain=FailureDomain.INTERNAL_BUG,
            retryability=Retryability.NEVER,
            details={
                "boundary": validation["boundary"],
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
                "revision_contract_hash": validation["revision_contract_hash"],
                "compiled_swarm_contract_hash": validation["compiled_swarm_contract_hash"],
            },
        )

    return {"version": "3.9", "services": {name: service}}


def compose_yaml(spec: dict[str, Any]) -> str:
    return yaml.safe_dump(spec, sort_keys=False, allow_unicode=False)


def _process_resource_limits(
    plan_limits: dict[str, Any] | None,
    process_limits: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge process resources without allowing a process to exceed its Plan."""
    result = dict(plan_limits or {})
    requested = dict(process_limits or {})

    if "cpu" in requested and result.get("cpu") not in (None, ""):
        try:
            value = float(requested["cpu"])
            ceiling = float(result["cpu"])
        except (TypeError, ValueError) as exc:
            raise DeploymentError(
                "Invalid process CPU resource limit.",
                stage="swarm_validation",
                code="SWARM_INVALID_PROCESS_RESOURCE",
            ) from exc
        if value <= 0 or value > ceiling:
            raise DeploymentError(
                f"Process CPU limit {value!r} exceeds the plan ceiling {ceiling!r}.",
                stage="swarm_validation",
                code="SWARM_PROCESS_CPU_LIMIT_EXCEEDED",
                user_message="A process resource limit exceeds the selected plan's CPU limit.",
            )
        result["cpu"] = value

    if "memory_mb" in requested and result.get("memory_mb") not in (None, ""):
        try:
            value = int(requested["memory_mb"])
            ceiling = int(result["memory_mb"])
        except (TypeError, ValueError) as exc:
            raise DeploymentError(
                "Invalid process memory resource limit.",
                stage="swarm_validation",
                code="SWARM_INVALID_PROCESS_RESOURCE",
            ) from exc
        if value <= 0 or value > ceiling:
            raise DeploymentError(
                f"Process memory limit {value!r}MB exceeds the plan ceiling {ceiling!r}MB.",
                stage="swarm_validation",
                code="SWARM_PROCESS_MEMORY_LIMIT_EXCEEDED",
                user_message="A process resource limit exceeds the selected plan's memory limit.",
            )
        result["memory_mb"] = value

    # Only CPU and memory are consumable by the current Swarm compiler.
    return result


class SwarmRuntime:
    """Create/update/remove the real Docker Swarm services."""

    def __init__(self, client=None):
        self.client = client or get_docker_client()
        self._last_apply_operation: dict[str, Any] | None = None
        self._last_apply_recovery: dict[str, Any] = {}

    def assert_active(self) -> dict[str, Any]:
        try:
            info = self.client.info()
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Cannot inspect the Docker daemon: {exc}",
                stage="swarm_validation",
                code="DOCKER_UNAVAILABLE",
                recoverable=True,
            ) from exc
        swarm = info.get("Swarm") or {}
        if str(swarm.get("LocalNodeState") or "").lower() != "active":
            raise DeploymentError(
                "The connected Docker daemon is not an active Swarm node.",
                stage="swarm_validation",
                code="SWARM_NOT_ACTIVE",
                user_message="Initialize or join Docker Swarm on the Docker manager used by PassDeployer.",
            )
        if not bool(swarm.get("ControlAvailable")):
            raise DeploymentError(
                "The connected Docker node is not a Swarm manager.",
                stage="swarm_validation",
                code="SWARM_NOT_MANAGER",
                user_message="PassDeployer must connect to a Docker Swarm manager.",
            )
        return swarm

    def reconcile_public_routing(
        self,
        *,
        service_name: str,
        service_id: str | None = None,
        endpoints: Iterable[Any],
        networks: Iterable[str] = (),
    ) -> bool:
        """Repair Traefik labels and proxy network membership on a live Swarm service."""
        from docker.types import NetworkAttachmentConfig

        service = self.client.services.get(_validate_service_name(service_name))
        service.reload()
        self._assert_service_owned(service, service_id=service_id)

        public_endpoints = [
            endpoint
            for endpoint in (endpoints or ())
            if bool(getattr(endpoint, "enabled", True))
            and str(getattr(endpoint, "exposure", "") or "").lower() == "public"
            and str(getattr(endpoint, "protocol", "") or "").lower() in {"http", "https", "ws"}
            and getattr(endpoint, "target_port", None)
        ]
        if not public_endpoints:
            return False

        spec = dict(service.attrs.get("Spec") or {})
        task_template = dict(spec.get("TaskTemplate") or {})
        current_labels = dict(spec.get("Labels") or {})
        labels = {
            key: value
            for key, value in current_labels.items()
            if not str(key).startswith("traefik.")
        }
        labels["traefik.enable"] = "true"
        labels["traefik.swarm.network"] = "proxy_net"

        for index, endpoint in enumerate(public_endpoints):
            host = str(getattr(endpoint, "hostname", "") or "").strip().lower().rstrip(".")
            if not host:
                continue
            token = re.sub(
                r"[^a-z0-9-]",
                "-",
                f"{service_name}-{getattr(endpoint, 'name', '')}".lower(),
            ).strip("-")[:50]
            if not token:
                token = f"{_validate_service_name(service_name)}-ep-{index}"
            tick = chr(96)
            rule = f"Host({tick}{host}{tick})"
            path = str(getattr(endpoint, "path", "") or "").strip()
            if path:
                rule = f"{rule} && PathPrefix({tick}{path}{tick})"
            labels[f"traefik.http.routers.{token}.rule"] = rule
            labels[f"traefik.http.routers.{token}.entrypoints"] = "web"
            labels[f"traefik.http.routers.{token}.service"] = token
            labels[f"traefik.http.routers.{token}.priority"] = str(10000 + index)
            labels[f"traefik.http.services.{token}.loadbalancer.server.port"] = str(int(getattr(endpoint, "target_port")))
            health_path = (getattr(endpoint, "metadata", None) or {}).get("healthcheck_path")
            if health_path:
                labels[f"traefik.http.services.{token}.loadbalancer.healthcheck.path"] = str(health_path)
                labels[f"traefik.http.services.{token}.loadbalancer.healthcheck.interval"] = "2s"
                labels[f"traefik.http.services.{token}.loadbalancer.healthcheck.timeout"] = "2s"

        if not any(
            str(key).startswith("traefik.http.routers.") and str(key).endswith(".rule")
            for key in labels
        ):
            return False

        self.ensure_network("proxy_net", attachable=True)
        existing_aliases_by_name = {}
        for item in task_template.get("Networks") or ():
            if not isinstance(item, dict):
                continue
            target = str(item.get("Target") or item.get("target") or "").strip()
            aliases = item.get("Aliases") or item.get("aliases") or []
            if target:
                try:
                    target_name = str(self.client.networks.get(target).name or target)
                except Exception:
                    target_name = target
                existing_aliases_by_name[target_name] = list(aliases or [])

        desired_names = []
        seen_names = set()
        for network_name in list(networks or ()) + ["proxy_net"]:
            name = str(network_name or "").strip()
            if name and name not in seen_names:
                desired_names.append(name)
                seen_names.add(name)

        for item in task_template.get("Networks") or ():
            if not isinstance(item, dict):
                continue
            target = str(item.get("Target") or item.get("target") or "").strip()
            if not target:
                continue
            try:
                name = str(self.client.networks.get(target).name or "").strip()
            except Exception:
                name = target
            if name and name not in seen_names:
                desired_names.append(name)
                seen_names.add(name)

        service.update(
            labels=labels,
            networks=[
                NetworkAttachmentConfig(target=name, aliases=existing_aliases_by_name.get(name, []))
                for name in desired_names
            ],
        )
        return True
    def ensure_network(
        self,
        name: str,
        *,
        attachable: bool = True,
        internal: bool | None = None,
        labels: Mapping[str, Any] | None = None,
    ) -> str:
        """Ensure a Swarm-compatible overlay network exists.

        Older PassDeployer versions created application private networks as
        bridge networks. When Swarm is active, those networks are unusable by
        Swarm services. Empty managed private networks can be replaced in-place;
        the shared proxy network, unrelated networks, and attached networks
        fail closed instead of being deleted behind the operator's back.
        """
        value = str(name or "").strip()
        if not value:
            raise DeploymentError(
                "Swarm network name is empty.",
                stage="network_creation",
                code="SWARM_NETWORK_INVALID",
            )

        self.assert_active()

        # The runtime owns the managed-by label. Additional labels are
        # preserved for scoped test ownership and other server-side metadata.
        requested_labels = {
            str(key): str(label_value)
            for key, label_value in dict(labels or {}).items()
            if str(key) != "managed-by"
        }
        managed_labels = {
            **requested_labels,
            "managed-by": "django-paas-deployer",
        }

        try:
            network = self.client.networks.get(value)
        except docker.errors.NotFound:
            try:
                network = self.client.networks.create(
                    value,
                    driver="overlay",
                    attachable=bool(attachable),
                    internal=bool(internal) if internal is not None else False,
                    labels=managed_labels,
                    check_duplicate=True,
                )
                # Docker's create response may contain only an ID/Warning.
                # Reload before validating driver and ownership metadata.
                network.reload()
            except docker.errors.APIError as exc:
                if getattr(exc, "status_code", None) == 409:
                    network = self.client.networks.get(value)
                else:
                    raise DeploymentError(
                        f"Unable to create Swarm overlay network {value!r}: {exc}",
                        stage="network_creation",
                        code="SWARM_NETWORK_CREATE_FAILED",
                        recoverable=True,
                    ) from exc
            except docker.errors.DockerException as exc:
                raise DeploymentError(
                    f"Unable to create Swarm overlay network {value!r}: {exc}",
                    stage="network_creation",
                    code="SWARM_NETWORK_CREATE_FAILED",
                    recoverable=True,
                ) from exc

        attrs = network.attrs or {}
        driver = str(attrs.get("Driver") or "").strip().lower()
        labels = dict(attrs.get("Labels") or {})
        containers = attrs.get("Containers") or {}
        if driver == "overlay":
            label_mismatches = {
                key: {"expected": expected, "actual": labels.get(key)}
                for key, expected in requested_labels.items()
                if labels.get(key) != expected
            }
            if label_mismatches:
                raise DeploymentError(
                    f"Existing Swarm network {value!r} does not match the requested ownership labels.",
                    stage="network_validation",
                    code="SWARM_NETWORK_OWNERSHIP_MISMATCH",
                    details={"network": value, "label_mismatches": label_mismatches},
                )
            if internal is not None and bool(attrs.get("Internal", False)) != bool(internal):
                raise DeploymentError(
                    f"Swarm network {value!r} conflicts with the immutable revision's internal-network policy.",
                    stage="network_validation",
                    code="SWARM_NETWORK_POLICY_MISMATCH",
                    details={"network": value, "expected_internal": bool(internal), "actual_internal": bool(attrs.get("Internal", False))},
                )
            return network.id

        owned = labels.get("managed-by") == "django-paas-deployer"

        if owned and not containers and value != "proxy_net":
            # This is a safe migration of the legacy private-network rows that
            # were accidentally created as bridge networks before the runtime
            # became Swarm-first. Preserve every existing label (including
            # test-run ownership) so callers can still prove resource identity.
            label_conflicts = {
                key: {"existing": labels[key], "requested": expected}
                for key, expected in requested_labels.items()
                if key in labels and labels[key] != expected
            }
            if label_conflicts:
                raise DeploymentError(
                    f"Legacy Docker network {value!r} has conflicting ownership metadata.",
                    stage="network_validation",
                    code="SWARM_NETWORK_OWNERSHIP_MISMATCH",
                    details={"network": value, "label_conflicts": label_conflicts},
                )
            migrated_labels = {
                **labels,
                **requested_labels,
                "managed-by": "django-paas-deployer",
            }
            try:
                network.remove()
                network = self.client.networks.create(
                    value,
                    driver="overlay",
                    attachable=bool(attachable),
                    internal=bool(internal) if internal is not None else False,
                    labels=migrated_labels,
                    check_duplicate=True,
                )
                logger.warning(
                    "Migrated legacy managed Docker network '%s' from bridge to overlay for Swarm.",
                    value,
                )
                return network.id
            except docker.errors.DockerException as exc:
                raise DeploymentError(
                    f"Managed Docker network {value!r} could not be migrated to an overlay network: {exc}",
                    stage="network_creation",
                    code="SWARM_NETWORK_MIGRATION_FAILED",
                    recoverable=True,
                    user_message=(
                        "PassDeployer found an old private network that was created "
                        "without Swarm support and could not safely replace it. "
                        "Retry the deployment after the network is idle."
                    ),
                ) from exc

        if value == "proxy_net":
            ownership_note = "The shared proxy network must be migrated by an operator."
        elif owned:
            ownership_note = "It is owned by PassDeployer but still has attached containers."
        else:
            ownership_note = "It is not owned by PassDeployer."
        raise DeploymentError(
            f"Docker network {value!r} uses driver {driver or 'unknown'}, not overlay.",
            stage="network_creation",
            code="SWARM_NETWORK_DRIVER_MISMATCH",
            user_message=(
                f"Network {value!r} is not a Swarm overlay network and cannot be used "
                f"for this deployment. {ownership_note}"
            ),
            details={
                "network": value,
                "driver": driver or None,
                "owned": owned,
                "attached_container_count": len(containers),
                "required_driver": "overlay",
                "required_attachable": bool(attachable),
            },
        )

    def _local_manager_node_id(self) -> str | None:
        try:
            info = self.client.info()
            node_id = str((info.get("Swarm") or {}).get("NodeID") or "")
            if node_id:
                return node_id
            local_name = str(info.get("Name") or "")
            for node in self.client.nodes.list():
                attrs = node.attrs or {}
                if str((attrs.get("Description") or {}).get("Hostname") or "") == local_name:
                    return str(node.id)
        except Exception:
            pass
        return None

    def prepare_image(self, local_image_ref: str, service_name: str, tag: str) -> str:
        nodes = self.client.nodes.list()
        if len(nodes) <= 1:
            return local_image_ref
        registry = _registry()
        if not registry:
            raise DeploymentError(
                "A multi-node Swarm requires SWARM_IMAGE_REGISTRY.",
                stage="image_publish",
                code="SWARM_REGISTRY_REQUIRED",
                user_message=(
                    "Configure SWARM_IMAGE_REGISTRY before deploying to a multi-node Swarm."
                ),
            )
        remote_ref = _service_image_name(service_name, tag)
        repository, remote_tag = remote_ref.rsplit(":", 1)
        try:
            username = str(os.environ.get("SWARM_IMAGE_REGISTRY_USERNAME") or "").strip()
            password = os.environ.get("SWARM_IMAGE_REGISTRY_PASSWORD")
            if username and password:
                self.client.login(
                    username=username,
                    password=password,
                    registry=registry,
                )
            image = self.client.images.get(local_image_ref)
            image.tag(repository, tag=remote_tag)
            response = self.client.images.push(
                repository, tag=remote_tag, decode=True
            )
            if isinstance(response, (str, bytes, bytearray)):
                text = response.decode() if isinstance(response, (bytes, bytearray)) else response
                if "error" in text.lower():
                    raise DeploymentError(
                        text,
                        stage="image_publish",
                        code="SWARM_IMAGE_PUSH_FAILED",
                    )
            for row in response or ():
                if isinstance(row, dict) and row.get("error"):
                    raise DeploymentError(
                        str(row["error"]),
                        stage="image_publish",
                        code="SWARM_IMAGE_PUSH_FAILED",
                    )
            return remote_ref
        except DeploymentError:
            raise
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to publish image {remote_ref}: {exc}",
                stage="image_publish",
                code="SWARM_IMAGE_PUSH_FAILED",
                recoverable=True,
            ) from exc

    def _validate_image_artifact(
        self,
        image_ref: str,
        *,
        contract: RuntimeExecutionContract,
        provenance: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate image metadata and required executable files before Swarm mutation."""
        provenance = dict(provenance or {})
        try:
            image = self.client.images.get(image_ref)
            attrs = getattr(image, "attrs", {}) or {}
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to inspect runtime artifact {image_ref!r} before Swarm startup.",
                stage="image_validation",
                code="RUNTIME_ARTIFACT_INSPECTION_FAILED",
                recoverable=True,
                details={
                    **provenance,
                    "image_ref": image_ref,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            ) from exc

        image_config = dict(attrs.get("Config") or {})
        observed_entrypoint = tuple(str(item) for item in (image_config.get("Entrypoint") or ()))
        observed_cmd = tuple(str(item) for item in (image_config.get("Cmd") or ()))
        required_executables = list(dict.fromkeys(
            [
                *contract.required_executables,
                (
                    str(contract.args[0])
                    if contract.entrypoint_source == "IMAGE"
                    and contract.args
                    and str(contract.args[0]).startswith("/")
                    else ""
                ),
            ]
        ))
        required_executables = [value for value in required_executables if value]
        image_entrypoint_executable = (
            str(contract.image_entrypoint[0]).strip()
            if contract.entrypoint_source == "IMAGE" and contract.image_entrypoint
            else ""
        )
        diagnostics = {
            **provenance,
            "image_ref": image_ref,
            "image_digest": (
                next(
                    (
                        str(value)
                        for value in (getattr(image, "attrs", {}) or {}).get("RepoDigests") or ()
                        if str(value).strip()
                    ),
                    str(getattr(image, "id", "") or ""),
                )
            ),
            "image_entrypoint": list(observed_entrypoint),
            "image_cmd": list(observed_cmd),
            "os": str(attrs.get("Os") or ""),
            "architecture": str(attrs.get("Architecture") or ""),
            "expected_entrypoint": list(contract.image_entrypoint),
            "expected_cmd": list(contract.image_cmd),
            "required_executables": required_executables,
            "image_entrypoint_executable": image_entrypoint_executable,
            "contract_hash": contract.contract_hash(),
        }
        if contract.entrypoint_source == "IMAGE" and contract.image_entrypoint:
            if observed_entrypoint != contract.image_entrypoint:
                raise DeploymentError(
                    "The built runtime artifact does not preserve its image-owned ENTRYPOINT.",
                    stage="image_validation",
                    code="RUNTIME_ARTIFACT_ENTRYPOINT_MISMATCH",
                    user_message="The application artifact has invalid executable metadata and was stopped before Swarm startup.",
                    certainty=FailureCertainty.OBSERVED,
                    details=diagnostics | {
                        "failure_reason": "image_entrypoint_mismatch",
                        "observed_entrypoint": list(observed_entrypoint),
                    },
                )
            if contract.catalog_managed and contract.image_cmd and observed_cmd != contract.image_cmd:
                raise DeploymentError(
                    "The built catalog artifact does not preserve its Dockerfile CMD.",
                    stage="image_validation",
                    code="RUNTIME_ARTIFACT_CMD_MISMATCH",
                    user_message="The application image does not contain the expected startup command and was stopped before Swarm startup.",
                    certainty=FailureCertainty.OBSERVED,
                    details=diagnostics | {
                        "failure_reason": "image_cmd_mismatch",
                        "observed_cmd": list(observed_cmd),
                    },
                )

        def _validate_runtime_executable(executable: str, *, role: str = "executable") -> None:
            container = None
            absolute = executable.startswith("/")
            probe_name = f"passdeployer-runtime-preflight-{os.getpid()}-{abs(hash((role, executable))) % 100000}"
            try:
                if absolute:
                    resolve_expr = f"target={shlex.quote(executable)}"
                else:
                    resolve_expr = (
                        f"target={shlex.quote(executable)}; "
                        'target=$(command -v "$target" 2>/dev/null || true); '
                        'if [ -z "$target" ]; then exit 44; fi'
                    )

                probe_script = (
                    f"{resolve_expr}; "
                    'if [ ! -f "$target" ]; then exit 41; fi; '
                    'if [ ! -x "$target" ]; then exit 42; fi; '
                    'shebang=$(head -n 1 "$target" 2>/dev/null || true); '
                    'case "$shebang" in '
                    "'#!'*) "
                    "interpreter=$(printf '%s\\n' \"$shebang\" | awk '{print $1}' | sed 's/^#!//'); "
                    'if [ "$interpreter" = "/usr/bin/env" ]; then '
                    "interpreter_name=$(printf '%s\\n' \"$shebang\" | awk '{print $2}'); "
                    '[ -n "$interpreter_name" ] && command -v "$interpreter_name" >/dev/null 2>&1 || exit 43; '
                    'elif [ -n "$interpreter" ]; then '
                    'case "$interpreter" in '
                    '/*) [ -x "$interpreter" ] || exit 43;; '
                    '*) command -v "$interpreter" >/dev/null 2>&1 || exit 43;; '
                    'esac; else exit 43; fi;; '
                    'esac'
                )

                probe = self.client.containers.create(
                    image_ref,
                    command=["-lc", probe_script],
                    entrypoint=["/bin/sh"],
                    name=probe_name,
                )
                container = probe
                container.start()
                result = container.wait(timeout=15)
                status_code = (
                    int(result.get("StatusCode", 1))
                    if isinstance(result, dict)
                    else int(result or 1)
                )
                if status_code == 41:
                    raise RuntimeError("runtime file missing")
                if status_code == 42:
                    raise RuntimeError("runtime executable is not executable")
                if status_code == 43:
                    raise RuntimeError("runtime executable interpreter is invalid or missing")
                if status_code == 44:
                    raise RuntimeError("runtime entrypoint is not resolvable in PATH")
                if status_code != 0:
                    raise RuntimeError(
                        f"runtime executable probe failed with status {status_code}"
                    )
                diagnostics.setdefault(
                    "validated_executables" if role == "executable" else "validated_entrypoints",
                    [],
                ).append(executable)
            except DeploymentError:
                raise
            except Exception as exc:
                message = str(exc).lower()
                from deployments.common.exceptions import FailureCertainty
                if "not resolvable in path" in message:
                    code = "RUNTIME_ARTIFACT_ENTRYPOINT_NOT_FOUND"
                    certainty = FailureCertainty.OBSERVED
                elif "file missing" in message:
                    code = "RUNTIME_ARTIFACT_FILE_MISSING"
                    certainty = FailureCertainty.OBSERVED
                elif "not executable" in message:
                    code = "RUNTIME_ARTIFACT_EXECUTION_PERMISSION_DENIED"
                    certainty = FailureCertainty.OBSERVED
                elif "interpreter is invalid or missing" in message:
                    code = "RUNTIME_ARTIFACT_INTERPRETER_INVALID"
                    certainty = FailureCertainty.OBSERVED
                else:
                    code = "RUNTIME_ARTIFACT_EXECUTION_INVALID"
                    certainty = FailureCertainty.UNKNOWN
                raise DeploymentError(
                    (
                        f"Required runtime {role} {executable!r} could not be "
                        "validated in the built artifact."
                    ),
                    stage="image_validation",
                    code=code,
                    user_message=(
                        "The application artifact is missing or has an invalid "
                        "runtime executable."
                    ),
                    certainty=certainty,
                    details={
                        **diagnostics,
                        "executable": executable,
                        "role": role,
                        "inspection_error": str(exc),
                    },
                ) from exc
            finally:
                if container is not None:
                    try:
                        container.remove(force=True)
                    except Exception:
                        pass

        for executable in required_executables:
            _validate_runtime_executable(executable)

        if (
            image_entrypoint_executable
            and image_entrypoint_executable not in required_executables
        ):
            _validate_runtime_executable(
                image_entrypoint_executable,
                role="image ENTRYPOINT",
            )

        logger.info(
            "runtime artifact preflight: image=%s digest=%s entrypoint=%r cmd=%r "
            "os=%s arch=%s required_executables=%r contract_hash=%s",
            image_ref,
            diagnostics["image_digest"],
            diagnostics["image_entrypoint"],
            diagnostics["image_cmd"],
            diagnostics["os"],
            diagnostics["architecture"],
            diagnostics["required_executables"],
            diagnostics["contract_hash"],
        )
        return diagnostics

    def _apply_local_volume_pin(self, config, constraints: list[str]) -> list[str]:
        if not config.volumes or not bool(
            getattr(settings, "SWARM_LOCAL_VOLUME_PIN", True)
        ):
            return constraints
        if len(self.client.nodes.list()) <= 1:
            return constraints

        node_id = self._local_manager_node_id()
        explicit_ids = [
            item for item in constraints if item.startswith("node.id ")
        ]
        local_managed = [
            volume for volume in (config.volumes or ())
            if str(getattr(volume, "mount_type", "volume") or "volume").lower() == "volume"
            and str(getattr(volume, "driver", "local") or "local").lower() == "local"
        ]
        if local_managed and len(self.client.nodes.list()) > 1 and not node_id:
            raise DeploymentError(
                "Cannot determine the Docker node that owns the local volume.",
                stage="swarm_validation",
                code="SWARM_LOCAL_VOLUME_NODE_UNKNOWN",
                user_message=(
                    "PassDeployer cannot safely place this service because the "
                    "node-local volume owner could not be determined."
                ),
                details={
                    "volume_scope": "local",
                    "requested_constraints": explicit_ids,
                },
            )
        if local_managed and explicit_ids:
            expected = f"node.id == {node_id}" if node_id else ""
            if expected and any(item != expected for item in explicit_ids):
                raise DeploymentError(
                    "A local managed volume is provisioned on the Docker manager node, "
                    "but the deployment requests a different Swarm node.",
                    stage="swarm_validation",
                    code="SWARM_LOCAL_VOLUME_NODE_MISMATCH",
                    user_message=(
                        "This service uses node-local persistent storage. "
                        "Its Swarm placement must stay on the volume's node."
                    ),
                    details={
                        "volume_scope": "local",
                        "volume_node_id": node_id,
                        "requested_constraints": explicit_ids,
                    },
                )
        if node_id and not explicit_ids:
            constraints.append(f"node.id == {node_id}")
        return constraints

    def _container_health_status(self, container_id: str) -> str | None:
        """Read health from the container when Swarm TaskStatus omits it.

        Docker Engine versions/API responses do not consistently expose
        ContainerStatus.Health on a Swarm task. The node-local container
        inspection still exposes State.Health.Status when the task is on the
        Engine this client is connected to.
        """
        try:
            container = self.client.containers.get(container_id)
            container.reload()
            attrs = container.attrs or {}
            state = attrs.get("State") or {}
            health = state.get("Health") or {}
            return str(health.get("Status") or "").strip().lower() or None
        except Exception as exc:
            # In a multi-node Swarm, the task can live on a worker that is not
            # the node serving this Docker client. Keep health unknown in that
            # case; do not treat a failed inspection as evidence of health.
            logger.debug(
                "Unable to read container health for Swarm task container=%s: %s",
                container_id,
                exc,
            )
            return None

    def _task_states(
        self,
        service,
        *,
        inspect_missing_health: bool = False,
    ) -> tuple[SwarmTaskState, ...]:
        rows = []
        for task in service.tasks() or ():
            status = task.get("Status") or {}
            container_status = status.get("ContainerStatus") or {}
            container_id = str(container_status.get("ContainerID") or "").strip() or None
            health_status = (
                str((container_status.get("Health") or {}).get("Status") or "")
                .strip()
                .lower()
                or None
            )
            if (
                inspect_missing_health
                and not health_status
                and container_id
                and str(status.get("State") or "").strip().lower() == "running"
                and str(task.get("DesiredState") or "").strip().lower() == "running"
            ):
                health_status = self._container_health_status(container_id)

            task_spec = (task.get("Spec") or {}).get("ContainerSpec") or {}
            task_image = str(task_spec.get("Image") or "").strip() or None
            resource_limits = (
                ((task.get("Spec") or {}).get("Resources") or {}).get("Limits") or {}
            )
            try:
                exit_code = int(container_status.get("ExitCode"))
            except (TypeError, ValueError):
                exit_code = None
            try:
                memory_limit_bytes = int(resource_limits.get("MemoryBytes"))
            except (TypeError, ValueError):
                memory_limit_bytes = None
            try:
                nano_cpus = int(resource_limits.get("NanoCPUs"))
            except (TypeError, ValueError):
                nano_cpus = None
            node_name = None
            node_id = task.get("NodeID")
            if node_id:
                try:
                    node = self.client.nodes.get(node_id)
                    attrs = node.attrs or {}
                    node_name = str((attrs.get("Description") or {}).get("Hostname") or node.name)
                except Exception:
                    pass
            rows.append(
                SwarmTaskState(
                    task_id=str(task.get("ID") or ""),
                    desired_state=str(task.get("DesiredState") or ""),
                    state=str(status.get("State") or ""),
                    node_id=str(node_id) if node_id else None,
                    node_name=node_name,
                    error=str(status.get("Err") or ""),
                    message=str(status.get("Message") or ""),
                    image=task_image,
                    container_id=container_id,
                    status_timestamp=str(status.get("Timestamp") or "") or None,
                    health_status=health_status,
                    exit_code=exit_code,
                    memory_limit_bytes=memory_limit_bytes,
                    nano_cpus=nano_cpus,
                )
            )
        return tuple(rows)

    def inspect_service(self, name: str) -> SwarmServiceState | None:
        try:
            service = self.client.services.get(_validate_service_name(name))
        except docker.errors.NotFound:
            return None
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to inspect Swarm service {name!r}.",
                stage="swarm_inspection",
                code="SWARM_INSPECTION_UNKNOWN",
                recoverable=True,
                details={
                    "service": name,
                    "inspection": "UNKNOWN",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            ) from exc
        attrs = service.attrs or {}
        spec = attrs.get("Spec") or {}
        task_template = spec.get("TaskTemplate") or {}
        container_spec = task_template.get("ContainerSpec") or {}
        update_status = attrs.get("UpdateStatus") or {}
        mode = spec.get("Mode") or {}
        replicas = int((mode.get("Replicated") or {}).get("Replicas") or 0)
        restart_policy = task_template.get("RestartPolicy") or {}
        restart_condition = str(restart_policy.get("Condition") or "").strip().lower() or None
        restart_max_attempts = int(restart_policy.get("MaxAttempts") or 0)
        healthcheck = container_spec.get("Healthcheck") or {}
        healthcheck_test = healthcheck.get("Test") if isinstance(healthcheck, dict) else None
        healthcheck_configured = bool(
            healthcheck_test
            and [str(item).strip().upper() for item in healthcheck_test] != ["NONE"]
        )
        tasks = self._task_states(service, inspect_missing_health=healthcheck_configured)
        running = sum(
            1 for task in tasks
            if task.state.lower() == "running"
            and task.desired_state.lower() == "running"
        )
        return SwarmServiceState(
            name=str(service.name),
            service_id=str(service.id),
            replicas_desired=replicas,
            replicas_running=running,
            tasks=tasks,
            labels={
                str(key): str(value)
                for key, value in dict(spec.get("Labels") or {}).items()
            },
            service_image=str(container_spec.get("Image") or "").strip() or None,
            update_state=str(update_status.get("State") or "").strip().lower() or None,
            update_message=str(update_status.get("Message") or "").strip() or None,
            restart_condition=restart_condition,
            restart_max_attempts=restart_max_attempts,
            healthcheck_configured=healthcheck_configured,
        )

    def _service_logs_for_failure(self, name: str, *, tail: int = 200) -> str:
        """Best-effort failure logs from Docker or the persistent Fluent Bit store."""
        service = None
        labels = {}
        try:
            service = self.client.services.get(_validate_service_name(name))
            attrs = service.attrs or {}
            spec = attrs.get("Spec") or {}
            labels = dict(spec.get("Labels") or {})
            task_template = spec.get("TaskTemplate") or {}
            log_driver = dict(task_template.get("LogDriver") or {})
            if str(log_driver.get("Name") or "").lower() != "fluentd":
                raw_logs = service.logs(
                    stdout=True,
                    stderr=True,
                    timestamps=True,
                    tail=tail,
                )
                if isinstance(raw_logs, bytes):
                    return raw_logs.decode("utf-8", errors="replace")
                if raw_logs:
                    return "".join(
                        chunk.decode("utf-8", errors="replace")
                        if isinstance(chunk, bytes)
                        else str(chunk)
                        for chunk in raw_logs
                    )
        except Exception as exc:
            logger.debug(
                "Native Swarm service log retrieval unavailable for %s: %s",
                name,
                exc,
            )

        # Docker's Service.logs API only supports json-file/journald. With the
        # Fluentd driver, the durable log database is the canonical source.
        service_id = str(labels.get("passdeployer.service") or "").strip()
        if not service_id:
            return ""
        try:
            from django.conf import settings
            from logs.models import ServiceLogEntry

            alias = getattr(settings, "DEPLOYMENT_LOG_DB_ALIAS", None) or "default"
            query = ServiceLogEntry.objects.using(alias).filter(service_id=service_id)
            deployment_id = str(labels.get("passdeployer.deployment") or "").strip()
            if deployment_id:
                query = query.filter(deploy_id=deployment_id)
            rows = list(
                query.order_by("-ts", "-id")
                .values("ts", "stream", "message")[: max(1, min(int(tail), 1000))]
            )
            rows.reverse()
            return "".join(
                f"{row['ts'].isoformat() if row.get('ts') else ''} "
                f"[{row.get('stream') or 'stdout'}] {row.get('message') or ''}\n"
                for row in rows
            )
        except Exception as exc:
            logger.debug(
                "Persistent log lookup failed for Swarm service %s: %s",
                name,
                exc,
            )
            return ""

    def _task_logs_for_failure(self, task: SwarmTaskState, *, tail: int = 200) -> str:
        """Read exact task logs from Docker or the Fluent Bit PostgreSQL store."""
        if not task.container_id:
            return ""
        container = None
        labels = {}
        driver = ""
        try:
            container = self.client.containers.get(task.container_id)
            attrs = container.attrs or {}
            config = attrs.get("Config") or {}
            labels = dict(config.get("Labels") or {})
            host_config = attrs.get("HostConfig") or {}
            log_config = host_config.get("LogConfig") or {}
            driver = str(log_config.get("Type") or "").lower()
            if driver != "fluentd":
                raw_logs = container.logs(
                    stdout=True,
                    stderr=True,
                    timestamps=True,
                    tail=tail,
                )
                if isinstance(raw_logs, bytes):
                    return raw_logs.decode("utf-8", errors="replace")
                if not raw_logs:
                    return ""
                return "".join(
                    chunk.decode("utf-8", errors="replace")
                    if isinstance(chunk, bytes)
                    else str(chunk)
                    for chunk in raw_logs
                )
        except Exception as exc:
            logger.debug(
                "Native task log retrieval unavailable for task=%s container=%s: %s",
                task.task_id,
                task.container_id,
                exc,
            )
            # We still try the persistent store below. The task container may
            # have exited and the Docker SDK may no longer expose its config.

        service_id = str(
            labels.get("passdeployer.service")
            or labels.get("service.id")
            or labels.get("io.passdeployer.service")
            or ""
        ).strip()
        deployment_id = str(
            labels.get("passdeployer.deployment")
            or labels.get("deployment.id")
            or labels.get("io.passdeployer.deployment")
            or ""
        ).strip()
        try:
            from django.conf import settings
            from logs.models import ServiceLogEntry, ServiceLogStream

            alias = getattr(settings, "DEPLOYMENT_LOG_DB_ALIAS", None) or "default"
            stream_query = ServiceLogStream.objects.using(alias).filter(
                container_id=task.container_id
            )
            if service_id:
                stream_query = stream_query.filter(service_id=service_id)
            if deployment_id:
                stream_query = stream_query.filter(deploy_id=deployment_id)
            stream_ids = stream_query.values_list("id", flat=True)
            query = ServiceLogEntry.objects.using(alias).filter(
                stream_id__in=stream_ids,
            )
            if service_id:
                query = query.filter(service_id=service_id)
            if deployment_id:
                query = query.filter(deploy_id=deployment_id)
            rows = list(
                query.order_by("-ts", "-id")
                .values("ts", "stream", "message")[: max(1, min(int(tail), 1000))]
            )
            rows.reverse()
            return "".join(
                f"{row['ts'].isoformat() if row.get('ts') else ''} "
                f"[{row.get('stream') or 'stdout'}] {row.get('message') or ''}\\n"
                for row in rows
            )
        except Exception as exc:
            logger.debug(
                "Persistent task log lookup failed task=%s container=%s: %s",
                task.task_id,
                task.container_id,
                exc,
            )
            return ""

    def _task_container_diagnostics(self, task: SwarmTaskState) -> dict[str, Any]:
        """Collect safe local container state for a Swarm readiness failure."""
        result: dict[str, Any] = {
            "task_id": task.task_id,
            "container_id": task.container_id,
            "health_status": task.health_status,
            "exit_code": getattr(task, "exit_code", None),
            "oom_killed": None,
            "memory_limit_bytes": getattr(task, "memory_limit_bytes", None),
            "nano_cpus": getattr(task, "nano_cpus", None),
        }
        if not task.container_id:
            return result
        try:
            container = self.client.containers.get(task.container_id)
            container.reload()
            attrs = container.attrs or {}
            state = attrs.get("State") or {}
            config = attrs.get("Config") or {}
            host_config = attrs.get("HostConfig") or {}
            health = state.get("Health") or {}
            health_log = health.get("Log") or []
            recent_health = []
            for item in health_log[-5:]:
                recent_health.append(
                    {
                        "start": item.get("Start"),
                        "end": item.get("End"),
                        "exit_code": item.get("ExitCode"),
                        "output": str(item.get("Output") or "")[-2000:],
                    }
                )
            result.update(
                {
                    "container_status": str(attrs.get("State", {}).get("Status") or ""),
                    "health_status": (
                        str(health.get("Status") or task.health_status or "").strip().lower()
                        or None
                    ),
                    "health_failing_streak": health.get("FailingStreak"),
                    "running": state.get("Running"),
                    "restarting": state.get("Restarting"),
                    "exit_code": (
                        state.get("ExitCode")
                        if state.get("ExitCode") is not None
                        else task.exit_code
                    ),
                    "oom_killed": state.get("OOMKilled"),
                    "memory_limit_bytes": (
                        int(host_config.get("Memory") or 0)
                        or getattr(task, "memory_limit_bytes", None)
                    ),
                    "memory_swap_limit_bytes": int(host_config.get("MemorySwap") or 0) or None,
                    "nano_cpus": int(host_config.get("NanoCpus") or 0) or getattr(task, "nano_cpus", None),
                    "container_image": str(config.get("Image") or ""),
                    "error": str(state.get("Error") or ""),
                    "started_at": str(state.get("StartedAt") or ""),
                    "finished_at": str(state.get("FinishedAt") or ""),
                    "path": str(attrs.get("Path") or ""),
                    "args": list(attrs.get("Args") or []),
                    "entrypoint": list(config.get("Entrypoint") or []),
                    "cmd": list(config.get("Cmd") or []),
                    "health_log": recent_health,
                }
            )
        except Exception as exc:
            result["inspection_error"] = f"{type(exc).__name__}: {exc}"
        return result

    def _service_container_spec(self, name: str) -> dict[str, Any]:
        """Return the observed Swarm ContainerSpec using Docker-native fields."""
        service = self.client.services.get(_validate_service_name(name))
        attrs = getattr(service, "attrs", {}) or {}
        return dict(
            ((attrs.get("Spec") or {}).get("TaskTemplate") or {}).get("ContainerSpec")
            or {}
        )

    def _runtime_contract_failure(
        self,
        name: str,
        *,
        contract: RuntimeExecutionContract | None,
        expected_image: str | None,
        provenance: Mapping[str, Any] | None = None,
    ) -> DeploymentError | None:
        if contract is None:
            return None
        try:
            observed = self._service_container_spec(name)
        except Exception:
            return None
        validation = validate_swarm_contract(
            contract,
            service_doc={
                "entrypoint": None,
                "command": observed.get("Command"),
                "args": observed.get("Args"),
            },
            boundary="swarm_container_spec_observed",
        )
        if validation["valid"]:
            return None
        safe_provenance = dict(provenance or {})
        return DeploymentError(
            "The observed Swarm ContainerSpec does not match the canonical runtime execution contract.",
            stage="swarm_startup",
            code="RUNTIME_ENTRYPOINT_CONTRACT_VIOLATION",
            user_message=(
                "Deployment startup failed because the runtime execution contract "
                "changed before the application process was started."
            ),
            technical_message=(
                "Observed Swarm ContainerSpec differs from the expected runtime contract: "
                f"expected={validation['expected']!r}; actual={validation['actual']!r}; "
                f"service={name!r}"
            ),
            certainty="OBSERVED",
            details={
                **validation,
                **safe_provenance,
                "service": name,
                "expected_image": expected_image,
                "observed_container_spec": observed,
                "first_detected_boundary": "swarm_container_spec",
            },
        )

    def _startup_process_failure(
        self,
        *,
        service_name: str,
        task_id: str,
        exit_code: int | None,
        task_diagnostics: Mapping[str, Any],
        service_logs: str,
        expected_image: str | None,
        task_error: str = "",
        task_message: str = "",
        task_logs: str = "",
        provenance: Mapping[str, Any] | None = None,
    ) -> DeploymentError | None:
        """Classify process-level startup failures from exact task evidence.

        Service logs can include output from old/replaced Swarm tasks. Prefer logs
        collected directly from this task's container whenever available.
        """
        evidence_logs = task_logs if str(task_logs or "").strip() else service_logs
        evidence_source = "task_container" if str(task_logs or "").strip() else "service_fallback"
        combined = " ".join(
            value for value in (
                str(task_error or ""),
                str(task_message or ""),
                str(task_diagnostics.get("error") or ""),
                str(task_diagnostics.get("path") or ""),
                str(task_diagnostics.get("args") or ""),
                str(evidence_logs[-4000:] or ""),
            )
            if value
        ).lower()

        def _safe_diagnostic(value: Any, *, limit: int = 600) -> str:
            text = str(value or "").replace("\n", " ").replace("\r", " ")
            text = re.sub(
                r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b"
                r"(\s*[:=]\s*|\s+)[^\s,;]+",
                r"\1=[REDACTED]",
                text,
            )
            return text[:limit]

        def _safe_log_excerpt(value: Any, *, limit: int = 12000) -> str:
            text = str(value or "")
            text = re.sub(
                r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b"
                r"(\s*[:=]\s*|\s+)[^\s,;]+",
                r"\1=[REDACTED]",
                text,
            )
            return text[-limit:]

        matching_log_lines = [
            _safe_diagnostic(line, limit=500)
            for line in (evidence_logs or "").splitlines()
            if re.search(
                r"not found|no such file|exec:|error|fatal|permission denied|"
                r"command not found|cannot execute|failed to start|oom|out of memory|"
                r"killed process|signal 9",
                line,
                flags=re.IGNORECASE,
            )
        ][-8:]
        details = {
            **dict(provenance or {}),
            "boundary": "swarm_task_container",
            "service": service_name,
            "task_id": task_id,
            "exit_code": exit_code,
            "expected_image": expected_image,
            "task_error": _safe_diagnostic(task_error),
            "task_message": _safe_diagnostic(task_message),
            "task_diagnostics": dict(task_diagnostics),
            "task_logs": _safe_log_excerpt(task_logs),
            "service_logs": _safe_log_excerpt(service_logs),
            "log_evidence_source": evidence_source,
            "matching_task_log_lines": matching_log_lines,
            # Keep the old key for clients that already display it.
            "matching_service_log_lines": matching_log_lines,
        }
        if "exec format error" in combined:
            technical = (
                f"Swarm task {task_id!r} failed with an executable format error. "
                f"The observed command could not be executed by the container runtime."
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code="RUNTIME_ARTIFACT_INTERPRETER_INVALID",
                user_message=(
                    "The runtime executable is incompatible with the built application artifact."
                ),
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={**details, "failure_reason": "exec_format_error"},
            )
        if exit_code == 126 and "permission denied" in combined:
            technical = (
                f"Swarm task {task_id!r} failed with permission denied while starting "
                f"the application executable."
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code="RUNTIME_ARTIFACT_EXECUTION_PERMISSION_DENIED",
                user_message=(
                    "The runtime executable in the application artifact is not executable."
                ),
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={**details, "failure_reason": "permission_denied"},
            )
        if exit_code == 127 and "not found" in combined:
            first_command = (
                (task_diagnostics.get("args") or [""])[0]
                if isinstance(task_diagnostics.get("args"), (list, tuple))
                else task_diagnostics.get("args")
            )
            first_entrypoint = (
                (task_diagnostics.get("entrypoint") or [""])[0]
                if isinstance(task_diagnostics.get("entrypoint"), (list, tuple))
                else task_diagnostics.get("entrypoint")
            )
            first_cmd = (
                (task_diagnostics.get("cmd") or [""])[0]
                if isinstance(task_diagnostics.get("cmd"), (list, tuple))
                else task_diagnostics.get("cmd")
            )
            technical = (
                f"Swarm task {task_id!r} exited with code 127 and reported 'not found'. "
                f"task_error={_safe_diagnostic(task_error)!r}; "
                f"task_message={_safe_diagnostic(task_message)!r}; "
                f"container_error={_safe_diagnostic(task_diagnostics.get('error'))!r}; "
                f"container_path={_safe_diagnostic(task_diagnostics.get('path'))!r}; "
                f"entrypoint_executable={_safe_diagnostic(first_entrypoint)!r}; "
                f"container_args_executable={_safe_diagnostic(first_command)!r}; "
                f"image_cmd_executable={_safe_diagnostic(first_cmd)!r}; "
                f"matching_task_log_lines={matching_log_lines!r}"
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code="SWARM_APPLICATION_PROCESS_EXITED",
                user_message=(
                    "The application process exited during startup. "
                    "Review deployment diagnostics for the exact executable error."
                ),
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={**details, "failure_reason": "exit_127_not_found"},
            )
        if exit_code == 137:
            oom_killed = task_diagnostics.get("oom_killed")
            memory_limit_bytes = task_diagnostics.get("memory_limit_bytes")
            memory_limit_mb = (
                round(int(memory_limit_bytes) / (1024 * 1024), 1)
                if memory_limit_bytes not in (None, "", 0, "0")
                else None
            )
            confirmed_oom = oom_killed is True
            if confirmed_oom:
                code = "SWARM_TASK_OOM_KILLED"
                reason = "exit_137_oom_confirmed"
                user_message = (
                    "Docker confirmed that the application container was OOM-killed. "
                    "Check its memory limit and the node's available memory."
                )
                cause = "Docker confirmed OOMKilled=true."
            else:
                code = "SWARM_TASK_EXIT_137"
                reason = "exit_137_oom_unconfirmed"
                user_message = (
                    "The application container exited with status 137. This is commonly "
                    "associated with SIGKILL, but Docker did not confirm an OOM kill. "
                    "Check the node and Docker daemon logs for the exact cause."
                )
                cause = (
                    "Exit status 137 is commonly associated with SIGKILL (128 + 9), "
                    "but the exit status alone does not prove the signal or an OOM event."
                )
            technical = (
                f"Swarm task {task_id!r} exited with status 137. {cause} "
                f"oom_killed={oom_killed!r}; memory_limit_bytes={memory_limit_bytes!r}; "
                f"memory_limit_mb={memory_limit_mb!r}; "
                f"container_error={_safe_diagnostic(task_diagnostics.get('error'))!r}; "
                f"inspection_error={_safe_diagnostic(task_diagnostics.get('inspection_error'))!r}; "
                f"task_error={_safe_diagnostic(task_error)!r}; "
                f"task_message={_safe_diagnostic(task_message)!r}; "
                f"log_evidence_source={evidence_source!r}; "
                f"matching_task_log_lines={matching_log_lines!r}"
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code=code,
                user_message=user_message,
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={
                    **details,
                    "failure_reason": reason,
                    "exit_status_interpretation": (
                        "commonly SIGKILL (128 + 9), but not conclusive"
                    ),
                    "oom_confirmed": confirmed_oom,
                    "oom_status": (
                        "confirmed" if confirmed_oom
                        else "not_confirmed" if oom_killed is False
                        else "unknown"
                    ),
                    "memory_limit_bytes": memory_limit_bytes,
                    "memory_limit_mb": memory_limit_mb,
                },
            )
        return None

    def wait_ready(
        self,
        name: str,
        *,
        timeout: float = 60.0,
        expected_image: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        expected_runtime_contract: RuntimeExecutionContract | None = None,
        provenance: Mapping[str, Any] | None = None,
    ) -> SwarmServiceState:
        """Wait until a Swarm service is running and, when configured, healthy."""
        deadline = time.monotonic() + float(timeout)
        latest = None
        rollback_states = {
            "rollback_started",
            "rollback_paused",
            "rollback_completed",
        }
        while time.monotonic() < deadline:
            if cancel_check is not None and cancel_check():
                raise DeploymentError(
                    "Swarm readiness was cancelled.",
                    stage="swarm_startup",
                    code="SWARM_OPERATION_CANCELLED",
                    user_message="Deployment readiness was cancelled.",
                    details={"service": name},
                )
            latest = self.inspect_service(name)
            if latest is None:
                raise DeploymentError(
                    f"Swarm service {name!r} disappeared during deployment.",
                    stage="swarm_startup",
                    code="SWARM_SERVICE_MISSING",
                )

            if expected_image and latest.update_state in rollback_states:
                service_logs = self._service_logs_for_failure(name)
                technical = (
                    f"Swarm service {name!r} rolled back from the requested image. "
                    f"update_state={latest.update_state!r}; "
                    f"update_message={latest.update_message or ''!r}; "
                    f"expected_image={expected_image!r}; "
                    f"service_image={latest.service_image!r}; "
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
                        "update_state": latest.update_state,
                        "update_message": latest.update_message,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "service_logs": service_logs[-12000:],
                    },
                )

            contract_failure = self._runtime_contract_failure(
                name,
                contract=expected_runtime_contract,
                expected_image=expected_image,
                provenance=provenance,
            )
            if contract_failure is not None:
                raise contract_failure
            if (
                expected_image
                and latest.service_image
                and latest.service_image != expected_image
                and latest.update_state not in rollback_states
            ):
                service_logs = self._service_logs_for_failure(name)
                technical = (
                    f"Swarm service {name!r} changed its task image while deployment "
                    f"was waiting for readiness. expected_image={expected_image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"update_state={latest.update_state!r}; "
                    f"service_logs={service_logs[-12000:]}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_SERVICE_SPEC_CHANGED",
                    user_message="The Swarm service changed while the deployment was starting it.",
                    technical_message=technical,
                    details={
                        "service": name,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "update_state": latest.update_state,
                        "service_logs": service_logs[-12000:],
                    },
                )

            # The service spec is validated against expected_image above. Do not
            # compare task image strings literally: Swarm may resolve a mutable
            # repo:tag into a digest-qualified task reference.
            running = [
                task for task in latest.tasks
                if task.state.lower() == "running"
                and task.desired_state.lower() == "running"
            ]
            desired = latest.replicas_desired
            if desired > 0 and len(running) >= desired:
                if latest.healthcheck_configured:
                    healthy_count = sum(
                        1 for task in running
                        if (task.health_status or "").lower() == "healthy"
                    )
                    if healthy_count >= desired:
                        return latest
                    if any((task.health_status or "").lower() == "unhealthy" for task in running):
                        service_logs = self._service_logs_for_failure(name)
                        technical = (
                            f"Swarm tasks are running but one or more are unhealthy: "
                            f"healthy={healthy_count}/{desired}; service={name!r}; "
                            f"service_logs={service_logs[-12000:]}"
                        )
                        raise DeploymentError(
                            technical,
                            stage="swarm_startup",
                            code="SWARM_HEALTHCHECK_FAILED",
                            user_message="One or more Swarm replicas failed their configured healthcheck.",
                            technical_message=technical,
                            details={
                                "replicas_desired": desired,
                                "replicas_running": len(running),
                                "healthy_replicas": healthy_count,
                                "service_logs": service_logs[-12000:],
                            },
                        )
                else:
                    return latest

            desired_running = [
                task for task in latest.tasks
                if task.desired_state.lower() == "running"
            ]
            terminal = [
                task for task in latest.tasks
                if task.state.lower() in {
                    "complete", "shutdown", "dead", "orphaned", "failed", "rejected"
                }
            ]
            active = [
                task for task in desired_running
                if task.state.lower() in {
                    "new",
                    "pending",
                    "assigned",
                    "accepted",
                    "preparing",
                    "ready",
                    "starting",
                    "running",
                }
            ]
            update_in_progress = str(latest.update_state or "").lower() in {
                "updating",
                "rollback_started",
                "rollback_paused",
            }

            # A terminal task whose DesiredState is already shutdown is still
            # evidence that the only task Swarm had for the desired service
            # lifecycle has died/replaced. The previous implementation filtered
            # terminal tasks down to DesiredState=running and then waited for the
            # full timeout when Swarm had no replacement task. That hid the real
            # failure and made WordPress/Apache shutdowns look like a hang.
            restartable_failure = (
                str(latest.restart_condition or "").lower() in {"on-failure", "any"}
                and any(
                    task.state.lower() in {"failed", "rejected"}
                    for task in terminal
                )
            )
            # With an automatic restart policy, a failed task is not a
            # terminal service failure while Swarm still desires replicas.
            # Replacement scheduling can take longer than a fixed grace
            # window (for example while a node is under resource pressure).
            # Keep observing until a replacement becomes active or the
            # overall readiness deadline expires; only then report failure.
            restartable_replacement_pending = (
                restartable_failure
                and not active
                and not running
                and desired > 0
                and not update_in_progress
            )
            if restartable_replacement_pending:
                time.sleep(1)
                continue
            terminal_without_replacement = (
                terminal
                and not active
                and not running
                and desired > 0
                and not update_in_progress
            )
            service_scaled_to_zero = (
                desired <= 0
                and not active
                and not running
                and not update_in_progress
                and bool(latest.tasks)
            )

            if terminal_without_replacement or service_scaled_to_zero:
                task = (
                    max(
                        terminal,
                        key=lambda item: str(item.status_timestamp or ""),
                    )
                    if terminal
                    else latest.tasks[-1]
                )
                service_logs = self._service_logs_for_failure(name)
                exit_code = None
                status_attrs = {}
                runtime_command = None
                runtime_args = None
                try:
                    service = self.client.services.get(_validate_service_name(name))
                    service_spec = (service.attrs or {}).get("Spec") or {}
                    container_spec = (
                        (service_spec.get("TaskTemplate") or {}).get("ContainerSpec")
                        or {}
                    )
                    runtime_command = container_spec.get("Command")
                    runtime_args = container_spec.get("Args")
                    raw_tasks = service.tasks() or []
                    for raw in raw_tasks:
                        if str(raw.get("ID") or "") != str(task.task_id):
                            continue
                        status_attrs = raw.get("Status") or {}
                        break
                    exit_code = (status_attrs.get("ContainerStatus") or {}).get("ExitCode")
                except Exception:
                    pass

                contract_failure = self._runtime_contract_failure(
                    name,
                    contract=expected_runtime_contract,
                    expected_image=expected_image,
                    provenance=provenance,
                )
                if contract_failure is not None:
                    contract_failure.details = {
                        **contract_failure.details,
                        "task_id": task.task_id,
                        "state": task.state,
                        "desired_state": task.desired_state,
                        "container_id": task.container_id,
                        "exit_code": exit_code,
                    }
                    raise contract_failure

                task_diagnostics = self._task_container_diagnostics(task)
                if exit_code is None:
                    exit_code = task_diagnostics.get("exit_code")
                if exit_code is None:
                    exit_code = getattr(task, "exit_code", None)
                if exit_code is None:
                    match = re.search(
                        r"non-zero exit\s*\((\d+)\)",
                        str(task.error or task.message or ""),
                        flags=re.IGNORECASE,
                    )
                    if match:
                        exit_code = int(match.group(1))
                task_logs = self._task_logs_for_failure(task)
                evidence_logs = task_logs if str(task_logs or "").strip() else service_logs
                startup_failure = self._startup_process_failure(
                    service_name=name,
                    task_id=task.task_id,
                    exit_code=exit_code,
                    task_diagnostics=task_diagnostics,
                    service_logs=service_logs,
                    task_logs=task_logs,
                    expected_image=expected_image,
                    task_error=task.error,
                    task_message=task.message,
                    provenance=provenance,
                )
                if startup_failure is not None:
                    raise startup_failure

                code = (
                    "SWARM_SERVICE_SCALED_TO_ZERO"
                    if service_scaled_to_zero
                    else "SWARM_TASK_TERMINATED"
                )
                user_message = (
                    "The Swarm service was scaled to zero before the deployment became ready."
                    if service_scaled_to_zero
                    else "The Swarm task terminated before the service became ready."
                )
                log_source = (
                    "task_container" if str(task_logs or "").strip()
                    else "service_fallback"
                )
                try:
                    from deploy.event_pipeline import sanitize
                    safe_log_evidence = sanitize(evidence_logs[-12000:])
                except Exception:
                    safe_log_evidence = "[log excerpt withheld: sanitization unavailable]"
                technical = (
                    f"Swarm readiness ended before a running task was available: "
                    f"service={name!r}; task_id={task.task_id}; state={task.state}; "
                    f"desired_state={task.desired_state}; exit_code={exit_code!r}; "
                    f"node={task.node_name or task.node_id or ''}; "
                    f"container_id={task.container_id or ''}; "
                    f"replicas_desired={latest.replicas_desired}; "
                    f"replicas_running={latest.replicas_running}; "
                    f"runtime_command={runtime_command!r}; runtime_args={runtime_args!r}; "
                    f"expected_image={expected_image!r}; task_image={task.image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"update_state={latest.update_state!r}; "
                    f"update_message={latest.update_message or ''!r}; "
                    f"log_evidence_source={log_source!r}; task_logs={safe_log_evidence}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code=code,
                    user_message=user_message,
                    technical_message=technical,
                    details={
                        "task_id": task.task_id,
                        "state": task.state,
                        "desired_state": task.desired_state,
                        "exit_code": exit_code,
                        "node_id": task.node_id,
                        "node_name": task.node_name,
                        "container_id": task.container_id,
                        "task_image": task.image,
                        "replicas_desired": latest.replicas_desired,
                        "replicas_running": latest.replicas_running,
                        "runtime_command": runtime_command,
                        "runtime_args": runtime_args,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "update_state": latest.update_state,
                        "update_message": latest.update_message,
                        "task_diagnostics": task_diagnostics,
                        "task_logs": task_logs[-12000:],
                        "log_evidence_source": log_source,
                        "service_logs": service_logs[-12000:],
                    },
                )

            failed = [
                task for task in latest.tasks
                if task.state.lower() in {"failed", "rejected"}
            ]
            if (
                failed
                and not restartable_failure
                and not update_in_progress
                and not active
            ):
                task = max(
                    failed,
                    key=lambda item: str(item.status_timestamp or ""),
                )
                task_detail = task.error or task.message or task.state
                service_logs = self._service_logs_for_failure(name)
                contract_failure = self._runtime_contract_failure(
                    name,
                    contract=expected_runtime_contract,
                    expected_image=expected_image,
                    provenance=provenance,
                )
                if contract_failure is not None:
                    raise contract_failure
                task_diagnostics = self._task_container_diagnostics(task)
                exit_code = task_diagnostics.get("exit_code")
                if exit_code is None:
                    exit_code = task.exit_code
                if exit_code is None:
                    match = re.search(
                        r"non-zero exit\s*\((\d+)\)",
                        str(task.error or task.message or ""),
                        flags=re.IGNORECASE,
                    )
                    if match:
                        exit_code = int(match.group(1))
                        task_diagnostics["exit_code"] = exit_code
                task_logs = self._task_logs_for_failure(task)
                startup_failure = self._startup_process_failure(
                    service_name=name,
                    task_id=task.task_id,
                    exit_code=exit_code,
                    task_diagnostics=task_diagnostics,
                    service_logs=service_logs,
                    task_logs=task_logs,
                    expected_image=expected_image,
                    task_error=task.error,
                    task_message=task.message,
                    provenance=provenance,
                )
                if startup_failure is not None:
                    raise startup_failure
                log_evidence = task_logs if str(task_logs or "").strip() else service_logs
                try:
                    from deploy.event_pipeline import sanitize
                    safe_log_evidence = sanitize(log_evidence[-4000:])
                except Exception:
                    safe_log_evidence = "[log excerpt withheld: sanitization unavailable]"
                technical = (
                    f"Swarm task failed: {task_detail}; "
                    f"task_id={task.task_id}; node={task.node_name or task.node_id or ''}; "
                    f"container_id={task.container_id or ''}; exit_code={exit_code!r}; "
                    f"oom_killed={task_diagnostics.get('oom_killed')!r}; "
                    f"memory_limit_bytes={task_diagnostics.get('memory_limit_bytes')!r}; "
                    f"container_error={task_diagnostics.get('error') or ''!r}; "
                    f"expected_image={expected_image!r}; task_image={task.image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"update_state={latest.update_state!r}; "
                    f"update_message={latest.update_message or ''!r}; "
                    f"task_logs={safe_log_evidence}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_TASK_FAILED",
                    user_message="The Swarm task failed to start. Review deployment diagnostics for the application error.",
                    technical_message=technical,
                    details={
                        "task_id": task.task_id,
                        "desired_state": task.desired_state,
                        "state": task.state,
                        "status_timestamp": task.status_timestamp,
                        "node_id": task.node_id,
                        "node_name": task.node_name,
                        "container_id": task.container_id,
                        "exit_code": exit_code,
                        "error": task.error,
                        "message": task.message,
                        "task_image": task.image,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "update_state": latest.update_state,
                        "update_message": latest.update_message,
                        "task_diagnostics": task_diagnostics,
                        "task_logs": task_logs[-12000:],
                        "log_evidence_source": (
                            "task_container" if str(task_logs or "").strip()
                            else "service_fallback"
                        ),
                        "service_logs": service_logs[-12000:],
                    },
                )
            time.sleep(1)

        final_contract_failure = self._runtime_contract_failure(
            name,
            contract=expected_runtime_contract,
            expected_image=expected_image,
            provenance=provenance,
        )
        if final_contract_failure is not None:
            raise final_contract_failure

        final_exit_failure = None
        final_active_tasks = [
            task for task in (latest.tasks if latest else ())
            if task.desired_state.lower() == "running"
            and task.state.lower() in {
                "new", "pending", "assigned", "accepted",
                "preparing", "ready", "starting", "running",
            }
        ]
        final_failed_tasks = [
            task for task in (latest.tasks if latest else ())
            if task.state.lower() in {"failed", "rejected"}
        ]
        # Historical failed tasks are useful context, but must not be promoted
        # to the cause when a newer desired task is still pending or running.
        if not final_active_tasks and final_failed_tasks:
            final_task = max(
                final_failed_tasks,
                key=lambda item: str(item.status_timestamp or ""),
            )
            diagnostics = self._task_container_diagnostics(final_task)
            task_logs = self._task_logs_for_failure(final_task)
            final_exit_failure = self._startup_process_failure(
                service_name=name,
                task_id=final_task.task_id,
                exit_code=diagnostics.get("exit_code") or final_task.exit_code,
                task_diagnostics=diagnostics,
                service_logs=self._service_logs_for_failure(name),
                task_logs=task_logs,
                expected_image=expected_image,
                task_error=final_task.error,
                task_message=final_task.message,
                provenance=provenance,
            )
        if final_exit_failure is not None:
            raise final_exit_failure

        # Once readiness has expired, a failed task with no active desired
        # replacement is the concrete cause, even if Swarm's UpdateStatus had
        # temporarily remained "updating". Do not downgrade that evidence to
        # a generic readiness timeout.
        if not final_active_tasks and final_failed_tasks:
            final_task = max(
                final_failed_tasks,
                key=lambda item: str(item.status_timestamp or ""),
            )
            final_diagnostics = self._task_container_diagnostics(final_task)
            final_task_logs = self._task_logs_for_failure(final_task)
            final_service_logs = self._service_logs_for_failure(name)
            final_log_evidence = (
                final_task_logs if str(final_task_logs or "").strip()
                else final_service_logs
            )
            try:
                from deploy.event_pipeline import sanitize
                safe_task_error = sanitize(final_task.error or final_task.message or final_task.state)
                safe_container_error = sanitize(final_diagnostics.get("error") or "")
                safe_log_evidence = sanitize(final_log_evidence[-12000:])
            except Exception:
                safe_task_error = "[task error withheld: sanitization unavailable]"
                safe_container_error = "[container error withheld: sanitization unavailable]"
                safe_log_evidence = "[log excerpt withheld: sanitization unavailable]"
            generic_failure = (
                f"Swarm task failed after readiness deadline: "
                f"service={name!r}; task_id={final_task.task_id}; "
                f"state={final_task.state}; desired_state={final_task.desired_state}; "
                f"exit_code={final_diagnostics.get('exit_code') or final_task.exit_code!r}; "
                f"node={final_task.node_name or final_task.node_id or ''}; "
                f"container_id={final_task.container_id or ''}; "
                f"oom_killed={final_diagnostics.get('oom_killed')!r}; "
                f"memory_limit_bytes={final_diagnostics.get('memory_limit_bytes')!r}; "
                f"task_error={safe_task_error!r}; "
                f"container_error={safe_container_error!r}; "
                f"log_evidence_source={'task_container' if str(final_task_logs or '').strip() else 'service_fallback'!r}; "
                f"task_logs={safe_log_evidence}"
            )
            raise DeploymentError(
                generic_failure,
                stage="swarm_startup",
                code="SWARM_TASK_FAILED",
                user_message=(
                    "The Swarm task failed and no replacement became ready before "
                    "the startup deadline. Review the exact task diagnostics."
                ),
                technical_message=generic_failure,
                certainty=FailureCertainty.OBSERVED,
                details={
                    "task_id": final_task.task_id,
                    "state": final_task.state,
                    "desired_state": final_task.desired_state,
                    "status_timestamp": final_task.status_timestamp,
                    "node_id": final_task.node_id,
                    "node_name": final_task.node_name,
                    "container_id": final_task.container_id,
                    "exit_code": final_diagnostics.get("exit_code") or final_task.exit_code,
                    "task_error": safe_task_error,
                    "container_error": safe_container_error,
                    "task_diagnostics": final_diagnostics,
                    "task_logs": safe_log_evidence,
                    "log_evidence_source": (
                        "task_container" if str(final_task_logs or "").strip()
                        else "service_fallback"
                    ),
                    "service_logs": sanitize(final_service_logs[-12000:])
                    if "sanitize" in locals() else "[log excerpt withheld]",
                    "replicas_desired": latest.replicas_desired if latest else None,
                    "replicas_running": latest.replicas_running if latest else None,
                    "update_state": latest.update_state if latest else None,
                    "update_message": latest.update_message if latest else None,
                },
            )

        task_summary = [
            {
                "task_id": task.task_id,
                "desired_state": task.desired_state,
                "state": task.state,
                "node_name": task.node_name,
                "node_id": task.node_id,
                "error": task.error,
                "message": task.message,
                "image": task.image,
                "health_status": task.health_status,
                "status_timestamp": task.status_timestamp,
            }
            for task in (latest.tasks if latest else ())
        ]
        concise_tasks = "; ".join(
            (
                f"{item['state']}/{item['desired_state']}"
                f" node={item['node_name'] or item['node_id'] or '-'}"
                f" error={item['error'] or item['message'] or '-'}"
            )
            for item in task_summary
        )
        service_logs = self._service_logs_for_failure(name)
        task_diagnostics = [
            self._task_container_diagnostics(task)
            for task in (latest.tasks if latest else ())
        ]
        health_summary = "; ".join(
            (
                f"{item.get('task_id')}: health={item.get('health_status') or '-'} "
                f"container={item.get('container_status') or '-'} "
                f"exit={item.get('exit_code')!r}"
            )
            for item in task_diagnostics
        )
        technical = (
            f"Swarm service {name!r} did not reach a healthy/running task within {timeout:.0f}s. "
            f"expected_image={expected_image!r}; "
            f"service_image={latest.service_image if latest else None!r}; "
            f"update_state={latest.update_state if latest else None!r}; "
            f"update_message={latest.update_message if latest else None!r}; "
            f"tasks={concise_tasks or 'none'}; "
            f"health={health_summary or 'none'}; "
            f"task_diagnostics={task_diagnostics!r}; "
            f"service_logs={service_logs[-12000:]}"
        )
        raise DeploymentError(
            technical,
            stage="swarm_startup",
            code="SWARM_START_TIMEOUT",
            recoverable=True,
            details={
                "expected_image": expected_image,
                "service_image": latest.service_image if latest else None,
                "update_state": latest.update_state if latest else None,
                "update_message": latest.update_message if latest else None,
                "replicas_desired": latest.replicas_desired if latest else None,
                "replicas_running": latest.replicas_running if latest else None,
                "healthcheck_configured": latest.healthcheck_configured if latest else False,
                "tasks": task_summary,
                "task_container_diagnostics": task_diagnostics,
                "service_logs": service_logs[-12000:],
            },
        )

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

    def apply_processes(self, config, *, image_ref: str, operation_key: str | None = None, cancel_check: Callable[[], bool] | None = None, prepared_image_ref: str | None = None) -> dict[str, SwarmServiceState]:
        """Apply the ServiceProcess graph as independent Swarm services."""
        from dataclasses import replace

        process_specs = list((config.runtime_options or {}).get("processes") or [])
        if not process_specs:
            process_specs = [{
                "name": "web",
                "process_type": "web",
                "command": config.start_command,
                "entrypoint": config.entry_point,
                "enabled": True,
                "environment": {},
            }]

        service_id = str((config.labels or {}).get("service.id") or "").strip()
        preexisting_service_names = (
            set(self.service_names_for_service(service_id))
            if service_id
            else set()
        )
        recovery_operations: list[dict[str, Any]] = []
        self._last_apply_operation = None

        def build_recovery() -> dict[str, Any]:
            return {
                "service_id": service_id,
                "preexisting_service_names": sorted(preexisting_service_names),
                "operations": [dict(item) for item in recovery_operations],
                "rollback_services": sorted({
                    str(item["name"])
                    for item in recovery_operations
                    if item.get("preexisting") and item.get("mutation_succeeded")
                }),
                "remove_services": sorted({
                    str(item["name"])
                    for item in recovery_operations
                    if not item.get("preexisting") and item.get("mutation_succeeded")
                }),
            }

        self._last_apply_recovery = build_recovery()
        self.assert_active()
        prepared_ref = prepared_image_ref
        if cancel_check is not None and cancel_check():
            raise DeploymentError("Swarm process application was cancelled.", stage="swarm_apply", code="SWARM_OPERATION_CANCELLED")
        results: dict[str, SwarmServiceState] = {}
        desired_service_names: set[str] = set()
        for raw in process_specs:
            if not isinstance(raw, dict) or raw.get("enabled", True) is False:
                continue
            process_name = str(raw.get("name") or "web").strip().lower()
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9_.-]{0,30})", process_name):
                raise DeploymentError(
                    f"Invalid Swarm process name: {process_name!r}",
                    stage="swarm_validation",
                    code="SWARM_INVALID_PROCESS_NAME",
                )
            docker_name = config.name if process_name == "web" else _validate_service_name(f"{config.name}-{process_name}")
            desired_service_names.add(docker_name)
            process_environment = dict(config.environment or {})
            process_environment.update({str(k): str(v) for k, v in (raw.get("environment") or {}).items()})
            process_resources = _process_resource_limits(
                config.resource_limits,
                raw.get("resources") or {},
            )
            process_metadata = dict(raw.get("metadata") or {})
            process_runtime_options = dict(config.runtime_options or {})
            process_healthcheck = (
                raw.get("healthcheck")
                if "healthcheck" in raw
                else process_runtime_options.get("healthcheck")
            )
            process_runtime_options["healthcheck"] = dict(process_healthcheck or {})
            process_runtime_options["placement_constraints"] = list(
                process_metadata.get("placement_constraints")
                or process_runtime_options.get("placement_constraints")
                or []
            )
            process_contract = raw.get("execution_contract")
            catalog_process = bool(process_runtime_options.get("catalog_managed"))
            if process_contract and not catalog_process:
                process_runtime_options["execution_contract"] = process_contract
                process_runtime_options["execution_contracts"] = {
                    process_name: process_contract,
                }
            else:
                # Catalog executable semantics are reconstructed from the current
                # immutable Dockerfile/process graph. A legacy stored contract may
                # describe an obsolete ENTRYPOINT/CMD and must not reach Docker.
                process_runtime_options.pop("execution_contract", None)
                process_runtime_options.pop("execution_contracts", None)
            process_runtime_options["process_name"] = process_name
            process_endpoints = [
                endpoint for endpoint in (config.endpoints or ())
                if endpoint.process in (None, "", process_name)
            ] if process_name == "web" else [
                endpoint for endpoint in (config.endpoints or ())
                if endpoint.process == process_name
            ]
            # None is a meaningful process value here: for catalog
            # Dockerfiles it explicitly means "use the image-owned ENTRYPOINT".
            # Using raw.get("entrypoint") or config.entry_point resurrects stale
            # Deploy.entry_point compatibility data and overrides the image
            # bootstrap on Swarm. Only fall back to the legacy scalar when the
            # process graph does not contain an entrypoint key at all.
            process_entrypoint = (
                raw.get("entrypoint")
                if "entrypoint" in raw
                else (config.entry_point if process_name == "web" else None)
            )
            process_command = (
                raw.get("command")
                if "command" in raw
                else (config.start_command if process_name == "web" else None)
            )
            process_config = replace(
                config,
                name=docker_name,
                environment=process_environment,
                start_command=process_command,
                entry_point=process_entrypoint,
                endpoints=process_endpoints,
                resource_limits=process_resources,
                runtime_options=process_runtime_options,
                labels={
                    **dict(config.labels or {}),
                    "process.name": process_name,
                    "process.type": str(raw.get("process_type") or "custom"),
                },
            )
            replicas = _validate_replicas(raw.get("replicas") or 1)

            try:
                apply_kwargs = {"image_ref": prepared_ref or image_ref}
                try:
                    import inspect
                    parameters = inspect.signature(self.apply).parameters
                except (TypeError, ValueError):
                    parameters = {}
                optional_kwargs = {
                    "replicas": replicas,
                    "operation_key": (
                        f"{operation_key}:process:{process_name}"
                        if operation_key else None
                    ),
                    "cancel_check": cancel_check,
                    "prepared_image_ref": prepared_ref,
                    "wait_for_ready": False,
                }
                for key, value in optional_kwargs.items():
                    if key in parameters and value is not None:
                        apply_kwargs[key] = value
                results[process_name] = self.apply(process_config, **apply_kwargs)
                if self._last_apply_operation:
                    recovery_operations.append(dict(self._last_apply_operation))
                self._last_apply_recovery = build_recovery()
            except Exception as exc:
                if self._last_apply_operation:
                    recovery_operations.append(dict(self._last_apply_operation))
                recovery = build_recovery()
                self._last_apply_recovery = recovery
                if isinstance(exc, DeploymentError):
                    exc.details = {**exc.details, "swarm_recovery": recovery}
                raise

        if not results:
            recovery = build_recovery()
            self._last_apply_recovery = recovery
            raise DeploymentError(
                "No enabled runtime processes were available for the Swarm deployment.",
                stage="swarm_validation",
                code="SWARM_NO_ENABLED_PROCESSES",
                user_message="The deployment has no enabled runtime process to start.",
                details={"swarm_recovery": recovery},
            )

        stale_service_names = sorted(
            set(self.service_names_for_service(service_id)) - desired_service_names
        ) if service_id else []

        # Stale-process deletion is intentionally deferred until after the new
        # revision is activated. Removing an old process before activation would
        # make a later deployment failure unable to restore the previous runtime
        # graph. Cleanup is therefore best-effort and non-fatal after activation.
        recovery = build_recovery()
        recovery["stale_service_names"] = stale_service_names
        self._last_apply_recovery = recovery

        if stale_service_names:
            logger.info(
                "Deferring stale Swarm process cleanup until after activation "
                "for service=%s: %s",
                service_id,
                stale_service_names,
            )

        return results



    def cleanup_stale_process_services(
        self,
        *,
        service_id: str,
        desired_service_names: Iterable[str],
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Best-effort removal of process services no longer in the active graph."""
        service_id = str(service_id or "").strip()
        if not service_id:
            return [], []

        desired = {str(name) for name in desired_service_names}
        existing = set(self.service_names_for_service(service_id))
        stale = sorted(existing - desired)
        removed: list[str] = []
        failures: list[dict[str, str]] = []

        for name in stale:
            try:
                self.remove(name)
                removed.append(name)
            except Exception as exc:
                failures.append({"service": name, "error": str(exc)})

        if removed:
            logger.info(
                "Removed stale active-graph Swarm process services for service=%s: %s",
                service_id,
                removed,
            )
        if failures:
            logger.warning(
                "Some stale Swarm process services could not be removed for service=%s: %s",
                service_id,
                failures,
            )
        return removed, failures

    def cleanup_legacy_containers(self, *, service_id: str) -> int:
        """Remove old container-based runtime resources after Swarm activation."""
        removed = 0
        try:
            containers = self.client.containers.list(
                all=True,
                filters={"label": f"service.id={service_id}"},
            )
        except docker.errors.DockerException:
            return 0
        for container in containers:
            labels = getattr(container, "labels", {}) or {}
            if labels.get("managed-by") not in {"django-paas-deployer", "passdeployer"}:
                continue
            try:
                container.remove(force=True)
                removed += 1
            except docker.errors.DockerException:
                pass
        return removed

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

        spec = compile_compose_service(config, image_ref=image_ref, replicas=replicas)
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


    @staticmethod
    def _managed_service_labels(service) -> dict[str, str]:
        """Return service ownership labels, including legacy task-template labels.

        Older Swarm resources may carry PassDeployer labels only on the
        ContainerSpec. Merge those labels only when the service-level value is
        absent; a conflicting non-empty service label always wins and causes
        the normal exact-owner check to fail closed.
        """
        attrs = service.attrs or {}
        spec = attrs.get("Spec") or {}
        task_template = spec.get("TaskTemplate") or {}
        container_spec = task_template.get("ContainerSpec") or {}
        labels = {
            str(key): str(value)
            for key, value in dict(spec.get("Labels") or {}).items()
        }
        container_labels = {
            str(key): str(value)
            for key, value in dict(container_spec.get("Labels") or {}).items()
        }
        for key, value in container_labels.items():
            if value.strip() and not str(labels.get(key) or "").strip():
                labels[key] = value
        return labels

    @staticmethod
    def is_owned_service_labels(labels: Mapping[str, Any] | None, service_id: str) -> bool:
        """Verify current and known legacy PassDeployer service ownership labels."""
        values = {str(key): str(value) for key, value in dict(labels or {}).items()}
        expected = str(service_id or "").strip()
        managed_by = str(values.get("managed-by") or "").strip().lower()
        owner = next(
            (
                str(values.get(key) or "").strip()
                for key in (
                    "passdeployer.service",
                    "service.id",
                    "io.passdeployer.service",
                )
                if str(values.get(key) or "").strip()
            ),
            "",
        )
        return bool(
            expected
            and managed_by in {"django-paas-deployer", "passdeployer"}
            and owner == expected
        )

    def _assert_service_owned(
        self,
        service,
        *,
        service_id: str | None = None,
    ) -> None:
        expected = str(service_id or "").strip()
        if not expected:
            return
        labels = self._managed_service_labels(service)
        if not self.is_owned_service_labels(labels, expected):
            runtime_owner = next(
                (
                    labels.get(key)
                    for key in (
                        "passdeployer.service",
                        "service.id",
                        "io.passdeployer.service",
                    )
                    if labels.get(key)
                ),
                None,
            )
            raise DeploymentError(
                f"Refusing to mutate unowned Swarm service {getattr(service, 'name', '')!r}.",
                stage="swarm_ownership",
                code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
                user_message="The existing runtime resource cannot be proven to belong to this service.",
                details={
                    "service": str(getattr(service, "name", "") or ""),
                    "service_id": expected,
                    "managed_by": labels.get("managed-by"),
                    "runtime_service_id": runtime_owner,
                },
            )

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
        spec = compile_compose_service(config, image_ref=image_ref, replicas=replicas)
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

    def scale_service(
        self,
        name: str,
        replicas: int,
        *,
        timeout: float = 180.0,
        service_id: str | None = None,
    ) -> SwarmServiceState:
        """Scale an existing Swarm service without rebuilding its image."""
        self.assert_active()
        replicas = _validate_replicas(replicas)
        service = self.client.services.get(_validate_service_name(name))
        service.reload()
        self._assert_service_owned(service, service_id=service_id)
        from docker.types import ServiceMode
        operation = {
            "name": str(service.name),
            "preexisting": True,
            "mutation_started": True,
            "mutation_succeeded": False,
            "operation": "scale",
            "replicas": replicas,
        }
        try:
            service.update(mode=ServiceMode(mode="replicated", replicas=replicas))
            operation["mutation_succeeded"] = True
        except docker.errors.APIError as exc:
            raise DeploymentError(
                f"Unable to scale Swarm service {name!r}: {exc}",
                stage="swarm_scale",
                code="SWARM_SCALE_FAILED",
                recoverable=True,
                details={"service": name, "replicas": replicas},
            ) from exc
        finally:
            self._last_apply_operation = operation

        observed = self.inspect_service(name)
        if observed is None:
            raise DeploymentError(
                f"Swarm service {name!r} disappeared after scaling.",
                stage="swarm_scale",
                code="SWARM_SERVICE_MISSING",
            )
        if replicas == 0:
            return observed
        expected_image = observed.service_image
        return self.wait_ready(
            name,
            timeout=max(30.0, float(timeout)),
            expected_image=expected_image,
        )

    def rollback_service(self, name: str, *, service_id: str | None = None) -> bool:
        """Request a server-side rollback to the previous Swarm service spec."""
        service = self.client.services.get(_validate_service_name(name))
        service.reload()
        self._assert_service_owned(service, service_id=service_id)
        attrs = service.attrs or {}
        update_state = str((attrs.get("UpdateStatus") or {}).get("State") or "").strip().lower()
        if update_state in {"rollback_started", "rollback_paused", "rollback_completed"}:
            return False

        version = int(
            ((attrs.get("Version") or {}).get("Index"))
            or getattr(service, "version", 0)
            or 0
        )
        if version <= 0:
            raise DeploymentError(
                f"Cannot rollback Swarm service {name!r}: missing service version.",
                stage="rollback",
                code="SWARM_ROLLBACK_VERSION_MISSING",
            )

        api = self.client.api
        url = api._url("/services/{0}/update", service.id)
        response = api._post_json(
            url,
            data={},
            params={"version": version, "rollback": "previous"},
        )
        api._result(response, json=True)
        return True

    def stop(
        self,
        name: str,
        *,
        service_id: str | None = None,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if cancel_check is not None and cancel_check():
            raise DeploymentError(
                "Swarm stop was cancelled before runtime mutation.",
                stage="swarm_stop",
                code="SWARM_OPERATION_CANCELLED",
            )
        try:
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=service_id)
            # Use the same versioned Swarm update path as other replica changes.
            self.scale_service(name, 0, timeout=0.0, service_id=service_id)
        except docker.errors.NotFound:
            return

    def wait_service_group_stopped(self, service_id: str, *, timeout: float = 30.0) -> bool:
        """Wait until every managed Swarm process has zero running tasks."""
        deadline = time.monotonic() + max(float(timeout), 0.0)
        while True:
            names = self.service_names_for_service(service_id)
            if not names:
                return True
            pending = False
            for name in names:
                try:
                    state = self.inspect_service(name)
                except Exception:
                    pending = True
                    continue
                if state is not None and (
                    state.replicas_desired > 0 or state.replicas_running > 0
                ):
                    pending = True
                    break
            if not pending:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def drain_service_group(self, service_id: str, *, timeout: float = 60.0) -> bool:
        """Stop the owned process group and release stopped task containers."""
        names = self.service_names_for_service(service_id)
        task_container_ids: set[str] = set()
        for name in names:
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=str(service_id))
            for task in service.tasks() or ():
                status = task.get("Status") or {}
                container_id = str((status.get("ContainerStatus") or {}).get("ContainerID") or "").strip()
                if container_id:
                    task_container_ids.add(container_id)

        self.stop_service_group(str(service_id))
        deadline = time.monotonic() + max(float(timeout), 1.0)
        active_statuses = {"created", "running", "restarting", "paused"}
        while True:
            pending = False
            for container_id in sorted(task_container_ids):
                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to inspect task container {container_id!r} while draining.",
                        stage="swarm_drain",
                        code="SWARM_TASK_CONTAINER_INSPECTION_UNKNOWN",
                        recoverable=True,
                        details={"service_id": str(service_id), "container_id": container_id, "error": str(exc)},
                    ) from exc
                if str(getattr(container, "status", "") or "").lower() in active_statuses:
                    pending = True
                    break

            for name in names:
                try:
                    service = self.client.services.get(_validate_service_name(name))
                    service.reload()
                    self._assert_service_owned(service, service_id=str(service_id))
                    for task in service.tasks() or ():
                        status = task.get("Status") or {}
                        container_id = str(
                            (status.get("ContainerStatus") or {}).get("ContainerID") or ""
                        ).strip()
                        if container_id:
                            task_container_ids.add(container_id)
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to refresh Swarm task inventory for {name!r} while draining.",
                        stage="swarm_drain",
                        code="SWARM_TASK_INSPECTION_UNKNOWN",
                        recoverable=True,
                        details={"service_id": str(service_id), "service": name, "error": str(exc)},
                    ) from exc
                state = self.inspect_service(name)
                if state is not None and (state.replicas_desired > 0 or state.replicas_running > 0):
                    pending = True
                    break

            if not pending:
                for container_id in sorted(task_container_ids):
                    try:
                        container = self.client.containers.get(container_id)
                        container.reload()
                        if str(getattr(container, "status", "") or "").lower() not in active_statuses:
                            container.remove(force=True)
                    except docker.errors.NotFound:
                        continue
                    except docker.errors.DockerException as exc:
                        raise DeploymentError(
                            f"Unable to remove drained task container {container_id!r}.",
                            stage="swarm_drain",
                            code="SWARM_TASK_CONTAINER_REMOVE_FAILED",
                            recoverable=True,
                            details={"service_id": str(service_id), "container_id": container_id, "error": str(exc)},
                        ) from exc
                return True

            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def service_names_for_service(self, service_id: str) -> list[str]:
        expected = str(service_id or "").strip()
        if not expected:
            return []
        candidates: dict[str, Any] = {}
        try:
            # Prefer the deterministic identity derived from the live Service
            # row. A Docker service-name filter discovers the web service and
            # all process suffixes, including legacy services whose ownership
            # labels exist only on ContainerSpec rather than service Spec.
            from services.models import Service as ServiceModel

            service_row = ServiceModel.objects.filter(pk=expected).first()
            expected_name = (
                service_row.get_docker_service_name()
                if service_row is not None
                else ""
            )

            if expected_name:
                named_services = self.client.services.list(
                    filters={"name": expected_name}
                )
                for service in named_services:
                    candidate_name = str(getattr(service, "name", "") or "")
                    if not (
                        candidate_name == expected_name
                        or candidate_name.startswith(expected_name + "-")
                    ):
                        continue
                    labels = self._managed_service_labels(service)
                    if not self.is_owned_service_labels(labels, expected):
                        raise DeploymentError(
                            "A Swarm service matches this Service's deterministic runtime name, "
                            "but its PassDeployer ownership labels are missing or inconsistent.",
                            stage="swarm_ownership",
                            code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
                            user_message=(
                                "The existing Swarm runtime cannot be safely removed because "
                                "its ownership labels are missing or inconsistent."
                            ),
                            details={
                                "service": candidate_name,
                                "service_id": expected,
                                "managed_by": labels.get("managed-by"),
                                "runtime_service_id": (
                                    labels.get("passdeployer.service")
                                    or labels.get("service.id")
                                    or labels.get("io.passdeployer.service")
                                ),
                                "ownership_verified": False,
                            },
                        )
                    identity = str(
                        getattr(service, "id", "") or candidate_name
                    )
                    if identity:
                        candidates[identity] = service

            # A database row may outlive a runtime created under an older
            # naming convention. Fall back to exact owner-label discovery only
            # when the deterministic name found no current resources.
            if not candidates:
                for label_name in (
                    "passdeployer.service",
                    "service.id",
                    "io.passdeployer.service",
                ):
                    services = self.client.services.list(
                        filters={"label": f"{label_name}={expected}"}
                    )
                    for service in services:
                        identity = str(
                            getattr(service, "id", "")
                            or getattr(service, "name", "")
                        )
                        if identity:
                            candidates[identity] = service

            names = []
            for service in candidates.values():
                labels = self._managed_service_labels(service)
                if not self.is_owned_service_labels(labels, expected):
                    raise DeploymentError(
                        f"Refusing to manage Swarm service {getattr(service, 'name', '')!r}: "
                        "its ownership labels do not match this Service.",
                        stage="swarm_ownership",
                        code="SWARM_RESOURCE_OWNERSHIP_UNKNOWN",
                        user_message=(
                            "The existing Swarm runtime cannot be safely changed because "
                            "its ownership cannot be verified."
                        ),
                        details={
                            "service": str(getattr(service, "name", "") or ""),
                            "service_id": expected,
                            "managed_by": labels.get("managed-by"),
                            "runtime_service_id": (
                                labels.get("passdeployer.service")
                                or labels.get("service.id")
                                or labels.get("io.passdeployer.service")
                            ),
                            "ownership_verified": False,
                        },
                    )
                names.append(str(service.name))
            return sorted(set(names))
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to enumerate Swarm services for service {service_id!r}.",
                stage="swarm_inspection",
                code="SWARM_GROUP_INSPECTION_UNKNOWN",
                recoverable=True,
                details={
                    "service_id": expected,
                    "inspection": "UNKNOWN",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            ) from exc

    def cleanup_stopped_task_containers(
        self,
        service_id: str,
        *,
        min_age_seconds: float = 300.0,
    ) -> dict[str, int]:
        """Remove old exited containers only for terminal tasks of an owned service.

        Swarm retains task history after a service update. A short grace period
        preserves recent failure diagnostics, and the desired-state check
        prevents deleting containers for tasks Swarm is still trying to run.
        """
        summary = {"seen": 0, "removed": 0, "skipped": 0, "failed": 0}
        terminal_task_states = {
            "complete", "failed", "shutdown", "rejected", "orphaned", "remove",
        }
        terminal_desired_states = {"shutdown", "remove"}
        terminal_container_states = {"exited", "dead"}
        age_limit = max(0.0, float(min_age_seconds))

        try:
            names = self.service_names_for_service(str(service_id))
        except Exception:
            logger.warning(
                "Could not enumerate Swarm services for stopped-task cleanup service=%s.",
                service_id,
                exc_info=True,
            )
            summary["failed"] += 1
            return summary

        for name in names:
            try:
                service = self.client.services.get(_validate_service_name(name))
                service.reload()
                self._assert_service_owned(service, service_id=str(service_id))
                tasks = service.tasks() or ()
            except docker.errors.NotFound:
                continue
            except Exception:
                logger.warning(
                    "Could not inspect Swarm tasks for cleanup service=%s name=%s.",
                    service_id,
                    name,
                    exc_info=True,
                )
                summary["failed"] += 1
                continue

            for task in tasks:
                summary["seen"] += 1
                status = task.get("Status") or {}
                task_state = str(status.get("State") or "").strip().lower()
                desired_state = str(
                    task.get("DesiredState") or status.get("DesiredState") or ""
                ).strip().lower()
                if (
                    task_state not in terminal_task_states
                    or desired_state not in terminal_desired_states
                ):
                    summary["skipped"] += 1
                    continue

                updated_text = str(
                    task.get("UpdatedAt") or status.get("Timestamp") or ""
                ).strip()
                updated_at = parse_datetime(updated_text) if updated_text else None
                if updated_at is None:
                    summary["skipped"] += 1
                    continue
                if timezone.is_naive(updated_at):
                    updated_at = timezone.make_aware(
                        updated_at,
                        timezone.get_current_timezone(),
                    )
                age_seconds = (timezone.now() - updated_at).total_seconds()
                if age_seconds < age_limit:
                    summary["skipped"] += 1
                    continue

                container_id = str(
                    (status.get("ContainerStatus") or {}).get("ContainerID") or ""
                ).strip()
                if not container_id:
                    summary["skipped"] += 1
                    continue

                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                    container_state = str(
                        getattr(container, "status", "") or ""
                    ).lower()
                    if container_state not in terminal_container_states:
                        summary["skipped"] += 1
                        continue
                    container.remove(force=True)
                    summary["removed"] += 1
                except docker.errors.NotFound:
                    summary["skipped"] += 1
                except docker.errors.DockerException:
                    summary["failed"] += 1
                    logger.warning(
                        "Could not remove stopped task container %s for service=%s.",
                        container_id,
                        service_id,
                        exc_info=True,
                    )

        if summary["removed"]:
            logger.info(
                "Removed %s stale stopped Swarm task container(s) for service=%s.",
                summary["removed"],
                service_id,
            )
        return summary

    def restart_service_group(self, service_id: str, *, timeout: float = 60.0) -> dict[str, SwarmServiceState]:
        """Restart every managed process service for one application in order."""
        names = self.service_names_for_service(service_id)
        if not names:
            raise DeploymentError(
                f"No managed Swarm process services were found for service {service_id!r}.",
                stage="swarm_restart",
                code="SWARM_SERVICE_GROUP_NOT_FOUND",
                user_message="The service has no managed Swarm runtime to restart.",
                details={"service_id": str(service_id)},
            )
        states: dict[str, SwarmServiceState] = {}
        for name in names:
            current = self.inspect_service(name)
            target_replicas = max(1, int(current.replicas_desired or 1)) if current is not None else 1
            self.stop(name, service_id=str(service_id))
            deadline = time.monotonic() + float(timeout)
            while time.monotonic() < deadline:
                state = self.inspect_service(name)
                if state is None or state.replicas_running == 0:
                    break
                time.sleep(0.5)
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=str(service_id))
            states[name] = self.scale_service(
                name, target_replicas, timeout=timeout, service_id=str(service_id)
            )
        return states

    def stop_service_group(self, service_id: str) -> None:
        """Scale every managed process to zero, attempting all even on errors."""
        failures: list[dict[str, str]] = []
        for name in self.service_names_for_service(service_id):
            try:
                self.stop(name, service_id=str(service_id))
            except Exception as exc:
                failures.append({
                    "service": str(name),
                    "error": str(exc) or type(exc).__name__,
                    "error_type": type(exc).__name__,
                })
        if failures:
            raise DeploymentError(
                f"Unable to stop every Swarm process for service {service_id!r}.",
                stage="swarm_stop",
                code="SWARM_GROUP_STOP_FAILED",
                recoverable=True,
                details={
                    "service_id": str(service_id),
                    "failed_services": failures,
                },
            )

    def remove_service_group(self, service_id: str, *, timeout: float = 60.0) -> None:
        """Force-remove one owned Swarm process group and its local task containers.

        Swarm service removal is asynchronous and its task inventory can omit
        containers during restart/failure races. Capture task IDs first, then
        also discover local containers using exact PassDeployer ownership labels.
        Do not report convergence until the Swarm services and all locally
        visible, service-owned containers are gone.
        """
        expected_service_id = str(service_id or "").strip()
        if not expected_service_id:
            return

        names = self.service_names_for_service(expected_service_id)
        task_container_ids: set[str] = set()

        # Capture task IDs before deleting the service; after removal, Swarm may
        # immediately stop exposing the task history through Service.tasks().
        for name in names:
            try:
                service = self.client.services.get(_validate_service_name(name))
                service.reload()
                self._assert_service_owned(service, service_id=expected_service_id)
                for task in service.tasks() or ():
                    status = task.get("Status") or {}
                    container_id = str(
                        (status.get("ContainerStatus") or {}).get("ContainerID") or ""
                    ).strip()
                    if container_id:
                        task_container_ids.add(container_id)
            except docker.errors.NotFound:
                continue
            except docker.errors.DockerException as exc:
                raise DeploymentError(
                    f"Unable to inspect Swarm tasks for service {name!r} before deletion.",
                    stage="swarm_cleanup",
                    code="SWARM_TASK_INSPECTION_UNKNOWN",
                    recoverable=True,
                    details={
                        "service": name,
                        "service_id": expected_service_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                ) from exc

        def _local_owned_task_container_ids() -> set[str]:
            """Find node-local task containers even if Swarm omitted task IDs."""
            try:
                api_client = getattr(self.client, "api", None)
                raw_list = getattr(api_client, "containers", None)
                if callable(raw_list):
                    # APIClient.containers returns summary records (Id/Labels)
                    # without the per-container inspect requests made by the
                    # high-level Collection.list() helper. A task may disappear
                    # between a list and inspect during normal Swarm teardown.
                    records = raw_list(all=True)
                    raw_records = True
                else:
                    # Compatibility for lightweight test clients and older
                    # adapters that expose only the high-level collection.
                    records = self.client.containers.list(all=True)
                    raw_records = False
            except Exception as exc:
                raise DeploymentError(
                    "Unable to enumerate local Docker containers during Swarm cleanup.",
                    stage="swarm_cleanup",
                    code="SWARM_CONTAINER_INVENTORY_UNKNOWN",
                    recoverable=True,
                    details={
                        "service_id": expected_service_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                ) from exc

            found: set[str] = set()
            for record in records or ():
                if raw_records:
                    attrs = record if isinstance(record, dict) else {}
                    labels = dict(attrs.get("Labels") or {})
                    container_id = str(attrs.get("Id") or attrs.get("ID") or "").strip()
                else:
                    attrs = getattr(record, "attrs", None) or {}
                    config = attrs.get("Config") or {}
                    labels = dict(config.get("Labels") or attrs.get("Labels") or {})
                    if not labels:
                        try:
                            labels = dict(getattr(record, "labels", None) or {})
                        except Exception:
                            labels = {}
                    container_id = str(
                        getattr(record, "id", "")
                        or attrs.get("Id")
                        or attrs.get("ID")
                        or ""
                    ).strip()
                if not self.is_owned_service_labels(labels, expected_service_id):
                    continue
                if container_id:
                    found.add(container_id)
            return found

        # A fallback inventory is essential for older Swarm task records and
        # orphaned local containers. Ownership must match both managed-by and
        # the exact service UUID before any force removal is attempted.
        task_container_ids.update(_local_owned_task_container_ids())

        for name in names:
            self.remove(name, service_id=expected_service_id)

        deadline = time.monotonic() + max(float(timeout), 1.0)
        active_statuses = {"created", "running", "restarting", "paused"}
        last_remaining_services: list[str] = []
        last_remaining_containers: list[str] = []
        container_remove_errors: dict[str, str] = {}

        while True:
            try:
                last_remaining_services = self.service_names_for_service(
                    expected_service_id
                )
            except Exception as exc:
                raise DeploymentError(
                    "Unable to verify Swarm service removal.",
                    stage="swarm_cleanup",
                    code="SWARM_SERVICE_REMOVAL_UNKNOWN",
                    recoverable=True,
                    details={
                        "service_id": expected_service_id,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    },
                ) from exc

            task_container_ids.update(_local_owned_task_container_ids())
            pending_containers: list[str] = []

            for container_id in sorted(task_container_ids):
                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to inspect task container {container_id!r} during Swarm removal.",
                        stage="swarm_cleanup",
                        code="SWARM_TASK_CONTAINER_INSPECTION_UNKNOWN",
                        recoverable=True,
                        details={
                            "service_id": expected_service_id,
                            "container_id": container_id,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    ) from exc

                container_status = str(
                    getattr(container, "status", "") or ""
                ).strip().lower()

                # Wait until Swarm has removed its Service objects before
                # force-removing task containers; otherwise a live scheduler
                # could recreate a task while its service still exists.
                if last_remaining_services and container_status in active_statuses:
                    pending_containers.append(container_id)
                    continue

                try:
                    container.remove(force=True)
                    container_remove_errors.pop(container_id, None)
                except docker.errors.NotFound:
                    container_remove_errors.pop(container_id, None)
                    continue
                except docker.errors.DockerException as exc:
                    # Swarm can briefly retain an internal task reference after
                    # the service disappears. Retry until the cleanup deadline.
                    container_remove_errors[container_id] = str(exc)[:1000]
                    pending_containers.append(container_id)
                    continue

                # Verify the Docker daemon actually removed the container. A
                # successful API response alone is not treated as convergence.
                try:
                    remaining = self.client.containers.get(container_id)
                    remaining.reload()
                    pending_containers.append(container_id)
                except docker.errors.NotFound:
                    continue
                except docker.errors.DockerException as exc:
                    raise DeploymentError(
                        f"Unable to verify removal of task container {container_id!r}.",
                        stage="swarm_cleanup",
                        code="SWARM_TASK_CONTAINER_REMOVE_VERIFY_FAILED",
                        recoverable=True,
                        details={
                            "service_id": expected_service_id,
                            "container_id": container_id,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    ) from exc

            # Rescan after removals so containers created during the initial
            # teardown race cannot be mistaken for a fully-clean runtime.
            local_remaining = _local_owned_task_container_ids()
            last_remaining_containers = sorted(
                set(pending_containers) | local_remaining
            )

            if not last_remaining_services and not last_remaining_containers:
                logger.info(
                    "Removed Swarm runtime for service %s; task containers are absent.",
                    expected_service_id,
                )
                return

            if time.monotonic() >= deadline:
                raise DeploymentError(
                    f"Swarm runtime for service {expected_service_id!r} did not fully converge before the cleanup deadline.",
                    stage="swarm_cleanup",
                    code="SWARM_GROUP_REMOVE_TIMEOUT",
                    recoverable=True,
                    details={
                        "service_id": expected_service_id,
                        "remaining_services": list(last_remaining_services),
                        "remaining_container_ids": list(last_remaining_containers),
                        "container_remove_errors": dict(container_remove_errors),
                        "timeout_seconds": float(timeout),
                    },
                )

            time.sleep(0.25)

    def remove(
        self,
        name: str,
        *,
        service_id: str | None = None,
        operation_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if cancel_check is not None and cancel_check():
            raise DeploymentError(
                "Swarm removal was cancelled before runtime mutation.",
                stage="swarm_remove",
                code="SWARM_OPERATION_CANCELLED",
            )
        try:
            service = self.client.services.get(_validate_service_name(name))
            service.reload()
            self._assert_service_owned(service, service_id=service_id)
            service.remove()
        except docker.errors.NotFound:
            return

    def inspect_group(self, service_id: str, *, names: list[str] | None = None) -> dict[str, SwarmServiceState]:
        result: dict[str, SwarmServiceState] = {}
        names = names or self.service_names_for_service(service_id)
        for name in names:
            state = self.inspect_service(name)
            if state is not None:
                result[name] = state
        return result

    def primary_task_container(self, name: str):
        """Return the locally accessible running container from the inspected task snapshot.

        Reuse the same unfiltered task observation as inspect_service. A
        second Service.tasks(filters=...) request can return a different task
        set while Swarm is replacing a task, causing callers to observe a
        running replica but fail to locate its container.
        """
        state = self.inspect_service(name)
        if state is None:
            return None

        local_node_id = str(
            ((self.client.info() or {}).get("Swarm") or {}).get("NodeID") or ""
        )
        service_id = str(getattr(state, "service_id", "") or "").strip()
        service_name = str(getattr(state, "name", "") or "").strip()
        for task in state.tasks:
            if (
                str(getattr(task, "state", "") or "").strip().lower() != "running"
                or str(getattr(task, "desired_state", "") or "").strip().lower() != "running"
            ):
                continue
            task_id = str(getattr(task, "task_id", "") or "").strip()
            task_node_id = str(getattr(task, "node_id", "") or "").strip()
            if task_node_id and local_node_id and task_node_id != local_node_id:
                continue

            # A ContainerID carried by a running, desired task is authoritative.
            # Do not reject it solely because the local container state projection
            # is briefly behind the Swarm task state.
            container_id = str(getattr(task, "container_id", "") or "").strip()
            if container_id:
                try:
                    container = self.client.containers.get(container_id)
                    container.reload()
                    local_status = str(getattr(container, "status", "") or "").strip().lower()
                    if local_status not in {"exited", "dead", "removing"}:
                        return container
                except docker.errors.NotFound:
                    pass

            # ContainerStatus.ContainerID can be missing while the manager has
            # already counted a desired task as running. Discover only local
            # containers with exact Swarm service identity; try immutable task
            # ID first, then service ID, then deterministic service name.
            filters = []
            if task_id:
                filters.append({"label": f"com.docker.swarm.task.id={task_id}"})
            if service_id:
                filters.append({"label": f"com.docker.swarm.service.id={service_id}"})
            if service_name:
                filters.append({"label": f"com.docker.swarm.service.name={service_name}"})

            seen_container_ids: set[str] = set()
            for container_filter in filters:
                try:
                    candidates = self.client.containers.list(all=True, filters=container_filter)
                except docker.errors.DockerException:
                    continue
                for container in candidates:
                    container_key = str(getattr(container, "id", "") or "")
                    if container_key and container_key in seen_container_ids:
                        continue
                    if container_key:
                        seen_container_ids.add(container_key)
                    try:
                        container.reload()
                        labels = dict(getattr(container, "labels", None) or {})
                        candidate_service_id = str(labels.get("com.docker.swarm.service.id") or "")
                        candidate_service_name = str(labels.get("com.docker.swarm.service.name") or "")
                        if candidate_service_id and candidate_service_id != service_id:
                            continue
                        if candidate_service_name and candidate_service_name != service_name:
                            continue
                        if not candidate_service_id and candidate_service_name != service_name:
                            continue
                        candidate_task_id = str(labels.get("com.docker.swarm.task.id") or "")
                        if task_id and candidate_task_id and candidate_task_id != task_id:
                            continue
                        candidate_node_id = str(labels.get("com.docker.swarm.node.id") or "")
                        if task_node_id and candidate_node_id and candidate_node_id != task_node_id:
                            continue
                        local_status = str(getattr(container, "status", "") or "").strip().lower()
                        if local_status not in {"exited", "dead", "removing"}:
                            return container
                    except docker.errors.NotFound:
                        continue
        return None

    @staticmethod
    def _container_stats_sample(container) -> dict[str, Any]:
        """Read one non-streaming Docker stats sample."""
        try:
            return container.stats(stream=False) or {}
        except TypeError:
            # Some SDK/container test doubles do not accept stream=False.
            return container.stats() or {}

    @staticmethod
    def _cpu_percent(
        first: dict[str, Any],
        second: dict[str, Any],
        *,
        cpu_limit_cores: float | None = None,
    ) -> float | None:
        first_cpu = (first.get("cpu_stats") or {})
        second_cpu = (second.get("cpu_stats") or {})
        first_total = float((first_cpu.get("cpu_usage") or {}).get("total_usage") or 0)
        second_total = float((second_cpu.get("cpu_usage") or {}).get("total_usage") or 0)
        first_system = float(first_cpu.get("system_cpu_usage") or 0)
        second_system = float(second_cpu.get("system_cpu_usage") or 0)
        cpu_delta = second_total - first_total
        system_delta = second_system - first_system
        if cpu_delta < 0 or system_delta <= 0:
            return None
        online = float(second_cpu.get("online_cpus") or 0)
        if online <= 0:
            online = float(
                len(((second_cpu.get("cpu_usage") or {}).get("percpu_usage") or []))
                or 1
            )
        used_cores = (cpu_delta / system_delta) * online
        if cpu_limit_cores is not None and cpu_limit_cores > 0:
            return round((used_cores / cpu_limit_cores) * 100.0, 2)
        return round((used_cores / online) * 100.0, 2)

    @staticmethod
    def _memory_percent(
        sample: dict[str, Any],
        *,
        memory_limit_bytes: float | None = None,
    ) -> float | None:
        memory = sample.get("memory_stats") or {}
        used = float(memory.get("usage") or 0)
        limit = float(memory_limit_bytes or memory.get("limit") or 0)
        if used < 0 or limit <= 0:
            return None
        # cgroup v2 can expose cache separately; usage is still the
        # container's accounted memory and is the stable user-facing metric.
        return round((used / limit) * 100.0, 2)

    def service_stats(self, name: str) -> dict[str, Any]:
        state = self.inspect_service(name)
        result: dict[str, Any] = {
            "exists": state is not None,
            "running": bool(
                state
                and state.replicas_desired > 0
                and state.replicas_running == state.replicas_desired
            ),
            "replicas_desired": state.replicas_desired if state else 0,
            "replicas_running": state.replicas_running if state else 0,
            "tasks": [task.__dict__ for task in (state.tasks if state else ())],
            "cpu": None,
            "memory": None,
            "metrics_available": False,
            "metrics_reason": None,
        }
        if state is None:
            result["metrics_reason"] = "service_not_found"
            return result

        container = None
        try:
            container = self.primary_task_container(name)
        except Exception as exc:
            result["metrics_reason"] = f"container_lookup_failed: {exc}"
        if container is None:
            if not result["metrics_reason"]:
                result["metrics_reason"] = "task_container_not_available_on_this_docker_node"
            return result

        try:
            # One sample often has zero CPU delta. Two samples make CPU
            # measurement deterministic for short-lived API requests.
            first = self._container_stats_sample(container)
            time.sleep(0.25)
            second = self._container_stats_sample(container)
            container_attrs = getattr(container, "attrs", {}) or {}
            if not isinstance(container_attrs, dict):
                container_attrs = {}
            host_config = container_attrs.get("HostConfig", {}) or {}
            if not isinstance(host_config, dict):
                host_config = {}
            cpu_limit_cores = None
            try:
                nano_cpus = float(host_config.get("NanoCpus") or 0)
                if nano_cpus > 0:
                    cpu_limit_cores = nano_cpus / 1_000_000_000.0
                else:
                    cpu_quota = float(host_config.get("CpuQuota") or 0)
                    cpu_period = float(host_config.get("CpuPeriod") or 0)
                    if cpu_quota > 0 and cpu_period > 0:
                        cpu_limit_cores = cpu_quota / cpu_period
            except (TypeError, ValueError):
                cpu_limit_cores = None
            memory_limit_bytes = None
            try:
                configured_memory = float(host_config.get("Memory") or 0)
                if configured_memory > 0:
                    memory_limit_bytes = configured_memory
            except (TypeError, ValueError):
                memory_limit_bytes = None
            result["cpu"] = self._cpu_percent(
                first, second, cpu_limit_cores=cpu_limit_cores
            )
            result["memory"] = self._memory_percent(
                second, memory_limit_bytes=memory_limit_bytes
            )
            cpu_used_cores = None
            try:
                first_cpu = first.get("cpu_stats") or {}
                second_cpu = second.get("cpu_stats") or {}
                first_usage = first_cpu.get("cpu_usage") or {}
                second_usage = second_cpu.get("cpu_usage") or {}
                cpu_delta = float(second_usage.get("total_usage") or 0) - float(first_usage.get("total_usage") or 0)
                system_delta = float(second_cpu.get("system_cpu_usage") or 0) - float(first_cpu.get("system_cpu_usage") or 0)
                online = float(second_cpu.get("online_cpus") or len(second_usage.get("percpu_usage") or []) or 1)
                if cpu_delta > 0 and system_delta > 0:
                    cpu_used_cores = round((cpu_delta / system_delta) * online, 4)
            except (TypeError, ValueError):
                cpu_used_cores = None
            memory_stats = second.get("memory_stats") or {}
            memory_usage = float(memory_stats.get("usage") or 0)
            result["cpu_cores"] = cpu_used_cores
            result["cpu_limit_cores"] = round(cpu_limit_cores, 4) if cpu_limit_cores is not None else None
            result["memory_usage"] = memory_usage if memory_usage > 0 else None
            result["memory_limit"] = memory_limit_bytes
            result["metrics_available"] = (
                result["cpu"] is not None or result["memory"] is not None
            )
            if not result["metrics_available"]:
                result["metrics_reason"] = "docker_stats_returned_no_usable_counters"
        except Exception as exc:
            result["metrics_reason"] = f"docker_stats_failed: {exc}"
        return result

    def service_logs(self, name: str, *, tail: int | str = 200):
        """Read logs through Docker for local drivers or PostgreSQL for Fluent Bit."""
        try:
            service = self.client.services.get(_validate_service_name(name))
        except docker.errors.NotFound:
            return b""
        try:
            try:
                limit = max(1, min(int(tail), 1000))
            except (TypeError, ValueError):
                limit = 200
            # Docker SDK service objects normally expose attrs, but keep
            # the log API usable with lightweight adapters and partially
            # materialized service objects that only implement logs().
            attrs = getattr(service, "attrs", None) or {}
            task_template = attrs.get("Spec", {}).get("TaskTemplate") or {}
            driver = (task_template.get("LogDriver") or {}).get("Name") or ""
            if str(driver).lower() == "fluentd":
                return self._service_logs_for_failure(name, tail=limit).encode(
                    "utf-8", "replace"
                )

            raw = service.logs(
                stdout=True, stderr=True, timestamps=True, tail=tail, stream=False
            )
        except docker.errors.NotFound:
            return b""
        except Exception:
            # A logging driver may not expose the Engine logs API. The
            # PostgreSQL fallback remains the canonical source for managed apps.
            try:
                return self._service_logs_for_failure(
                    name,
                    tail=limit,
                ).encode("utf-8", "replace")
            except Exception:
                return b""

        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw)

        chunks: list[bytes] = []
        try:
            for chunk in raw:
                if isinstance(chunk, (bytes, bytearray)):
                    chunks.append(bytes(chunk))
                elif chunk:
                    chunks.append(str(chunk).encode("utf-8", "replace"))
        except TypeError:
            chunks.append(str(raw).encode("utf-8", "replace"))
        return b"".join(chunks)


def sync_swarm_nodes(*, cluster_name: str | None = None) -> dict[str, Any]:
    """Synchronize Swarm node facts and declarative admin settings."""
    from deploy.models import SwarmCluster, SwarmNode

    name = str(
        cluster_name
        or getattr(settings, "SWARM_CLUSTER_NAME", "")
        or os.environ.get("SWARM_CLUSTER_NAME", "default")
    ).strip() or "default"
    cluster, _ = SwarmCluster.objects.get_or_create(name=name)
    if not cluster.enabled:
        return {"status": "disabled", "cluster": cluster.name}

    runtime = SwarmRuntime()
    try:
        runtime.assert_active()
        docker_nodes = runtime.client.nodes.list()
    except Exception as exc:
        SwarmCluster.objects.filter(pk=cluster.pk).update(
            last_error=str(exc),
            updated_at=timezone.now(),
        )
        raise

    observed_ids = set()
    now = timezone.now()
    for node in docker_nodes:
        attrs = node.attrs or {}
        spec = attrs.get("Spec") or {}
        status = attrs.get("Status") or {}
        description = attrs.get("Description") or {}
        manager = attrs.get("ManagerStatus") or {}
        docker_id = str(node.id)
        observed_ids.add(docker_id)
        labels = dict(spec.get("Labels") or {})
        row, _ = SwarmNode.objects.get_or_create(
            docker_id=docker_id,
            defaults={
                "cluster": cluster,
                "hostname": str(description.get("Hostname") or node.name),
                "desired_availability": str(spec.get("Availability") or "active"),
                "desired_labels": labels,
            },
        )
        if row.cluster_id != cluster.pk:
            row.cluster_id = cluster.pk
        desired_availability = row.desired_availability or "active"
        desired_labels = dict(row.desired_labels or {})
        if desired_availability not in {"active", "pause", "drain"}:
            desired_availability = "active"
            row.desired_availability = desired_availability

        current_name = str(spec.get("Name") or description.get("Hostname") or node.name)
        current_role = str(spec.get("Role") or "")
        current_availability = str(spec.get("Availability") or "")
        if (
            current_availability != desired_availability
            or labels != desired_labels
        ):
            try:
                node.update(
                    {
                        "Name": current_name,
                        "Role": current_role,
                        "Availability": desired_availability,
                        "Labels": desired_labels,
                    }
                )
                labels = desired_labels
                current_availability = desired_availability
            except Exception as exc:
                row.last_error = str(exc)

        row.hostname = str(description.get("Hostname") or node.name)
        row.role = current_role
        row.observed_availability = current_availability
        row.observed_state = str(status.get("State") or "")
        row.address = str((manager.get("Addr") or "") or ((status.get("Addr") or "")))
        row.labels = labels
        row.cpus = int((description.get("Resources") or {}).get("NanoCPUs") or 0) // 1_000_000_000
        row.memory_bytes = int((description.get("Resources") or {}).get("MemoryBytes") or 0)
        row.manager_reachable = bool(manager.get("Leader") or manager.get("Addr"))
        row.last_synced_at = now
        row.save(update_fields=[
            "cluster", "hostname", "role", "desired_availability",
            "observed_availability", "observed_state", "address", "labels",
            "cpus", "memory_bytes", "manager_reachable", "last_synced_at",
            "last_error", "updated_at",
        ])

    stale = SwarmNode.objects.filter(cluster=cluster).exclude(docker_id__in=observed_ids)
    stale.update(manager_reachable=False, observed_state="missing", last_synced_at=now, updated_at=now)
    SwarmCluster.objects.filter(pk=cluster.pk).update(
        last_synced_at=now,
        last_error="",
        updated_at=now,
    )
    return {
        "status": "ok",
        "cluster": cluster.name,
        "nodes": len(docker_nodes),
        "reachable": sum(1 for node in docker_nodes if (node.attrs or {}).get("Status", {}).get("State") == "ready"),
    }
