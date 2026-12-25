"""Per-resource cleanup operations invoked by Django signal receivers."""
from __future__ import annotations

import logging
import docker.errors

from services.models import Service, ServiceRevision, ServiceNetworkAttachment, Volume, PrivateNetwork
from deployments.core.manager.volume_manager import Volume as DockerVolume
from deployments.core.manager.network_manager import Network

logger = logging.getLogger(__name__)

def _cleanup_volume_on_delete(sender, instance: Volume, **kwargs):
    """Remove the underlying Docker volume when a Volume row is deleted."""
    if getattr(instance, "_docker_cleanup_completed", False):
        return

    logger.info(
        "pre_delete Volume '%s' → removing Docker volume", instance.name
    )
    try:
        service = getattr(instance, "service", None) if instance.service_id else None
        application_id = dict(getattr(service, "source_config", {}) or {}).get("application_instance")
        docker_volume = DockerVolume(
            instance.get_docker_volume_name(),
            require_managed=True,
            volume_id=str(instance.pk),
            user_id=str(instance.user_id),
            service_id=str(instance.service_id or ""),
            application_id=str(application_id or ""),
            require_provenance=bool(getattr(instance, "released_at", None)),
        )
        try:
            raw_volume = docker_volume.client.volumes.get(instance.get_docker_volume_name())
        except docker.errors.NotFound:
            logger.info("Docker volume '%s' is already absent.", instance.name)
            return
        from deployments.core.volume_storage import docker_volume_matches_registry
        if not docker_volume_matches_registry(
            raw_volume,
            instance,
            service_id=instance.service_id,
            application_id=application_id,
        ):
            raise RuntimeError(
                f"Refusing to remove Docker volume '{instance.name}': ownership labels must match the registry."
            )
        docker_volume.remove()
        logger.info("Docker volume '%s' removed successfully", instance.name)
    except docker.errors.NotFound:
        return
    except Exception:
        logger.exception(
            "Failed to remove Docker volume '%s' during Volume pre_delete; refusing to delete the DB row.",
            instance.name,
        )
        raise

def _cleanup_network_on_delete(sender, instance: PrivateNetwork, **kwargs):
    """Remove an owned Docker network after dependent Services are deleted."""
    logger.info(
        "post_delete PrivateNetwork '%s' → removing owned Docker network",
        instance.name,
    )

    if Service.objects.filter(network_id=instance.pk).exists() or ServiceNetworkAttachment.objects.filter(network_id=instance.pk).exists():
        raise RuntimeError(
            f"Cannot delete private network '{instance.name}': "
            "one or more services still have an explicit network attachment."
        )

    docker_name = instance.get_docker_network_name()
    if not Network.network_exists(docker_name):
        logger.info(
            "Owned Docker network '%s' does not exist; nothing to remove",
            docker_name,
        )
        return

    try:
        docker_network = Network(name=docker_name)
        raw = docker_network.client.networks.get(docker_name)
        labels = dict(getattr(raw, "attrs", {}).get("Labels") or {})
        if labels.get("managed-by") != "django-paas-deployer":
            raise RuntimeError(
                f"Refusing to remove Docker network '{docker_name}': "
                "ownership label is missing or unexpected."
            )
        docker_network.remove()
        logger.info("Owned Docker network '%s' removed successfully", docker_name)
    except Exception as exc:
        logger.exception(
            "Failed to remove owned Docker network for PrivateNetwork '%s'",
            instance.name,
        )
        raise RuntimeError(
            f"Failed to remove Docker network '{docker_name}'."
        ) from exc

def _cleanup_revision_artifact_on_delete(sender, instance: ServiceRevision, **kwargs):
    """Delete the revision-owned source artifact before its DB row disappears."""
    artifact = getattr(instance, "artifact_file", None)
    name = str(getattr(artifact, "name", "") or "")
    if not name:
        return

    try:
        artifact.delete(save=False)
        logger.info(
            "Deleted ServiceRevision artifact '%s' for revision %s.",
            name,
            instance.pk,
        )
    except Exception as exc:
        logger.exception(
            "Failed to delete ServiceRevision artifact '%s' for revision %s.",
            name,
            instance.pk,
        )
        raise RuntimeError(
            f"Failed to remove revision artifact '{name}'."
        ) from exc

__all__ = [
    "_cleanup_volume_on_delete",
    "_cleanup_network_on_delete",
    "_cleanup_revision_artifact_on_delete",
    "DockerVolume",
    "Network",
    "logger",
]
