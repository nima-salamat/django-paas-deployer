"""Native immutable-revision to DeploymentPlan compilation."""

from __future__ import annotations

from typing import Any, Callable

from deployments.core.types import NetworkSpec, VolumeSpec, EndpointSpec
from deployments.planning import ConfigurationResolver, DeploymentPlanCompiler
from deployments.runtime import RuntimeBackend, RuntimeIdentity
from deployments.runtime.errors import RuntimeUnavailableError
from deployments.runtime.execution_contract import worker_provenance
from deployments.common.docker_identity import canonical_image_ref


class NativeDeploymentPlanCompiler:
    """Compile a native plan from a revision graph using supplied app boundaries."""

    def __init__(self, configuration_resolver, runtime_selection_resolver, plan_compiler) -> None:
        self.configuration_resolver = configuration_resolver
        self.runtime_selection_resolver = runtime_selection_resolver
        self.plan_compiler = plan_compiler

    def compile(
        self,
        *,
        deploy_item,
        service,
        container_name: str,
        runtime_graph,
        environment: dict[str, str],
        runtime_options: dict,
        resource_limits: dict,
        networks: list[tuple[str, str]],
        volume_specs: list[VolumeSpec],
        endpoint_specs: list[EndpointSpec],
        healthcheck_path,
        healthcheck_expected_status,
        healthcheck_timeout,
        image_tag_factory: Callable[[Any, Any], str],
    ):
        """Compile the native DeploymentPlan from the normalized ServiceRevision graph."""

        if runtime_graph is None:
            return None

        graph_metadata = dict(getattr(runtime_graph, "metadata", {}) or {})
        primary_contract = getattr(runtime_graph, "execution_contract", None)
        provenance = {
            **worker_provenance(),
            "deployment_id": str(deploy_item.pk),
            "service_id": str(service.pk),
            "revision_id": str(getattr(deploy_item, "revision_id", "") or ""),
            "revision_number": graph_metadata.get("revision"),
            "release_id": str(getattr(deploy_item, "release_id", "") or "") or None,
            "runtime_backend": RuntimeBackend.SWARM.value,
            "process_name": getattr(primary_contract, "process_name", None) or "web",
            "source_kind": graph_metadata.get("source_kind") or "",
            "catalog_id": graph_metadata.get("catalog_id"),
            "variant_id": graph_metadata.get("variant_id"),
            "definition_version": graph_metadata.get("definition_version"),
        }
        runtime_options = {
            **dict(runtime_options or {}),
            "source_kind": provenance["source_kind"],
            "deployment_provenance": provenance,
            "worker_provenance": {
                key: provenance[key]
                for key in ("worker_code_revision", "worker_started_at", "worker_instance_id")
            },
        }
        # The native Swarm adapter defaults to a read-only root filesystem if
        # this option is omitted. Carry the Service policy across the native
        # planning boundary explicitly; otherwise Ready Apps created with
        # service.read_only=False unexpectedly run read-only and the official
        # WordPress bootstrap cannot chown its initially empty document root.
        runtime_options.setdefault(
            "read_only",
            bool(getattr(service, "read_only", True)),
        )
        if primary_contract is not None:
            runtime_options["execution_contract"] = primary_contract.as_dict()

        network_specs = [
            NetworkSpec(name=str(name), driver=str(driver or "overlay"))
            for name, driver in networks
        ]
        resolver = self.configuration_resolver
        resolved = resolver.resolve(
            platform_policy={"resource_limits": dict(resource_limits)},
            revision_snapshot={
                "environment": dict(environment),
                "runtime_options": dict(runtime_options),
                "networks": network_specs,
                "volumes": list(volume_specs),
                "endpoints": list(endpoint_specs),
                "health_policy": {
                    "path": healthcheck_path,
                    "expected_status": list(healthcheck_expected_status or (200, 204)),
                    "timeout": healthcheck_timeout,
                },
            },
        )
        selection = self.runtime_selection_resolver.resolve(
            service=service,
            revision=getattr(deploy_item, "revision", None),
            deployment=deploy_item,
            probe=False,
        )
        if selection.backend != RuntimeBackend.SWARM.value:
            return None
        if not selection.availability.operator_enabled:
            raise RuntimeUnavailableError(
                "The selected runtime is disabled by operator policy.",
                code="runtime_disabled",
                details={"cluster": selection.cluster},
            )
        identity = RuntimeIdentity(
            service_id=str(service.pk),
            deployment_id=str(deploy_item.pk),
            revision_id=str(getattr(deploy_item, "revision_id", "") or "") or None,
            runtime_name=str(container_name),
        )
        return self.plan_compiler.compile(
            identity=identity,
            graph=runtime_graph,
            selection=selection,
            resolved=resolved,
            image_ref=canonical_image_ref(
                container_name,
                image_tag_factory(deploy_item.version, deploy_item.release_id),
            ),
        )
