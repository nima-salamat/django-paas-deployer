"""Django signal registration and backward-compatible cleanup exports.

Runtime cleanup implementations live under services.cleanup. This module
retains the historical receiver names and public helper imports so existing
callers continue to resolve their established symbols.
"""
from __future__ import annotations

import logging
import docker.errors

from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from .models import Service, ServiceRevision, ServiceNetworkAttachment, Volume, PrivateNetwork
from .deletion import ServiceDeletionConflict, ServiceDeletionCoordinator
from .cleanup.service import (
    _cancel_active_deployments_for_service,
    _remove_owned_volume_attachments,
    _remove_owned_docker_volume,
    _cleanup_service_releases,
    cleanup_service_resources,
    _cleanup_service_cache_images,
    _cleanup_service_volumes,
    _cleanup_service_log_records,
    Container,
    SwarmRuntime,
    DockerVolume,
    Image,
    PlanTypeChoices,
)
from .cleanup.resources import (
    _cleanup_volume_on_delete,
    _cleanup_network_on_delete,
    _cleanup_revision_artifact_on_delete,
    Network,
)

logger = logging.getLogger(__name__)


def delete_service_row_after_cleanup(service: Service) -> None:
    """Delete a Service row after an explicit resource cleanup pass."""
    setattr(service, "_docker_cleanup_completed", True)
    service.delete()


def delete_service_with_runtime_cleanup(service_id) -> None:
    """Run owned-resource cleanup before Django collects Service cascades."""
    ServiceDeletionCoordinator(
        cleanup_resources=cleanup_service_resources,
        delete_row=delete_service_row_after_cleanup,
    ).delete(service_id)


@receiver(pre_delete, sender=Service)
def delete_deploy_before_delete_service(sender, instance: Service, **kwargs):
    """Remove owned runtime resources under the Service lifecycle lock."""
    if getattr(instance, "_docker_cleanup_completed", False):
        return
    from deployments.core.state.locks import acquire_service_deployment_transaction_lock
    from services.lifecycle import bump_lifecycle

    # The transaction-scoped lock conflicts with a worker's session lock and
    # remains held until this Service deletion commits or rolls back. Bump the
    # generation before cleanup so any worker that lost its DB session also
    # fails its next lifecycle fence before another runtime side effect.
    with acquire_service_deployment_transaction_lock(instance.pk):
        generation = bump_lifecycle(instance.pk, desired_state="deleted")
        instance.lifecycle_generation = generation
        instance.desired_state = "deleted"
        cleanup_service_resources(instance)


@receiver(pre_delete, sender=Volume)
def cleanup_volume_on_delete(sender, instance: Volume, **kwargs):
    return _cleanup_volume_on_delete(sender, instance, **kwargs)


@receiver(post_delete, sender=PrivateNetwork)
def cleanup_network_on_delete(sender, instance: PrivateNetwork, **kwargs):
    return _cleanup_network_on_delete(sender, instance, **kwargs)


@receiver(pre_delete, sender=ServiceRevision)
def cleanup_revision_artifact_on_delete(sender, instance: ServiceRevision, **kwargs):
    return _cleanup_revision_artifact_on_delete(sender, instance, **kwargs)


@receiver(post_delete, sender=Service)
def cleanup_service_external_state(sender, instance: Service, **kwargs):
    """Remove service-owned logs stored outside the primary database."""
    try:
        deleted = _cleanup_service_log_records(instance.pk)
        logger.info(
            "Deleted service-owned log records for service %s: %s",
            instance.pk,
            deleted,
        )
    except Exception:
        logger.exception(
            "Failed to delete service-owned log records after Service %s deletion.",
            instance.pk,
        )
