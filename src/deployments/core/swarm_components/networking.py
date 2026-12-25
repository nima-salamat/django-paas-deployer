"""Swarm overlay network provisioning and public route repair."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable, Mapping

import docker

from deployments.common.exceptions import DeploymentError
from deployments.core.swarm_compiler import _validate_service_name

logger = logging.getLogger(__name__)


class SwarmNetworking:
    """Own network mutations while receiving runtime ownership checks explicitly."""

    def __init__(self, client, *, assert_active: Callable[[], Any], assert_service_owned: Callable[..., None], ensure_network: Callable[..., str]) -> None:
        self.client = client
        self.assert_active = assert_active
        self.assert_service_owned = assert_service_owned
        self._ensure_network = ensure_network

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
        self.assert_service_owned(service, service_id=service_id)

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

        self._ensure_network("proxy_net", attachable=True)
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
