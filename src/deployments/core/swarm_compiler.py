"""Compile normalized deployment configuration into a Swarm service spec.

This module owns the pure configuration-to-spec boundary. Docker client
lifecycle operations remain in :mod:`deployments.core.swarm`.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

import yaml

from deployments.common.docker_identity import canonical_swarm_service_name
from deployments.common.exceptions import (
    DeploymentError,
    FailureCertainty,
    FailureDomain,
    Retryability,
)
from deployments.core.routing import public_http_endpoints, resolve_public_host
from deployments.runtime.execution_contract import (
    RuntimeExecutionContract,
    validate_swarm_contract,
)



def _env_list(environment: dict[str, Any] | None) -> list[str]:
    return [f"{key}={value}" for key, value in sorted((environment or {}).items())]



def _mount_strings(volume_specs: Iterable[Any]) -> list[str]:
    mounts: list[str] = []
    for volume in volume_specs or ():
        source = str(getattr(volume, "source", "") or "")
        target = str(getattr(volume, "target", "") or "")
        if source and target:
            mode = str(getattr(volume, "mode", "rw") or "rw")
            mounts.append(f"{source}:{target}:{mode}")
    return mounts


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
