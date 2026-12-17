import logging

import docker.errors

from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from .models import Service, ServiceRevision, ServiceNetworkAttachment, Volume, PrivateNetwork
from deployments.core.manager.container_manager import Container
from deployments.core.swarm import SwarmRuntime, swarm_enabled
from deployments.core.manager.volume_manager import Volume as DockerVolume
from deployments.core.manager.image_manager import Image
from deployments.core.manager.network_manager import Network
from core.global_settings.config import PlanTypeChoices, SERVICE_STATUS_CHOICES

logger = logging.getLogger(__name__)


def _cancel_active_deployments_for_service(service: Service) -> None:
    """Request cancellation for every non-terminal deployment owned by a Service."""
    from deploy.models import Deploy, DeploymentStatusChoices
    from deployments.application.cancel import CancelDeploymentUseCase
    from deployments.infrastructure.django_cancellation import DjangoDeploymentCancellationGateway

    gateway = DjangoDeploymentCancellationGateway()
    deploys = list(
        Deploy.objects.filter(
            service_id=service.pk,
            status__in=(
                DeploymentStatusChoices.PENDING,
                DeploymentStatusChoices.RUNNING,
                DeploymentStatusChoices.ROLLING_BACK,
            ),
        ).only("pk", "status", "cancel_requested")
    )
    for deploy in deploys:
        result = CancelDeploymentUseCase(gateway).execute(deploy.pk)
        logger.info(
            "Requested cancellation for deploy %s before Service %s deletion: %s",
            deploy.pk,
            service.pk,
            result.decision.action.value,
        )


def _remove_owned_volume_attachments(service: Service, docker_volume: DockerVolume, docker_name: str) -> None:
    """Remove only PassDeployer-owned containers still holding a service volume."""
    client = docker_volume.client
    try:
        containers = client.containers.list(all=True, filters={"volume": docker_name})
    except Exception as exc:
        raise RuntimeError(
            f"Unable to inspect containers using Docker volume '{docker_name}'."
        ) from exc

    expected_service = str(service.pk)
    for raw in containers:
        labels = dict(getattr(raw, "labels", {}) or {})
        managed = labels.get("managed-by") in {"django-paas-deployer", "passdeployer"}
        owner = str(labels.get("passdeployer.service") or labels.get("service.id") or "")
        if not managed or owner != expected_service:
            raise RuntimeError(
                f"Refusing to remove container '{getattr(raw, 'name', raw.id)}' "
                f"while deleting service '{service.name}': the volume is attached to "
                "a container without matching PassDeployer ownership labels."
            )

        container_name = str(getattr(raw, "name", "") or raw.id)
        try:
            raw.reload()
        except Exception:
            pass

        if str(getattr(raw, "status", "") or "").lower() == "running":
            logger.info(
                "Stopping owned task container '%s' before removing volume '%s'.",
                container_name,
                service.name,
            )
            try:
                raw.stop(timeout=10)
            except Exception:
                logger.exception("Failed to stop owned container '%s' before volume cleanup.", container_name)
                raise RuntimeError(
                    f"Refusing to remove attached container '{container_name}' because it could not be stopped."
                )

        try:
            raw.remove(force=True)
            logger.info(
                "Removed owned container '%s' still attached to volume '%s'.",
                container_name,
                service.name,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to remove owned container '{container_name}' while cleaning "
                f"volume '{docker_name}'."
            ) from exc


def _remove_owned_docker_volume(service: Service, docker_volume: DockerVolume, docker_name: str) -> None:
    """Remove the volume after removing only containers with proven service ownership."""
    _remove_owned_volume_attachments(service, docker_volume, docker_name)
    try:
        docker_volume.remove()
        return
    except Exception as first_exc:
        if "volume is in use" not in str(first_exc).lower():
            raise

        # Swarm task/container removal and volume release can race very briefly.
        # Retry the normal non-forced volume delete after the owned attachments
        # have been removed; never force-delete an attached volume.
        for attempt in range(5):
            try:
                docker_volume.remove()
                return
            except Exception as exc:
                if "volume is in use" not in str(exc).lower():
                    raise
                if attempt == 4:
                    raise
                import time
                time.sleep(0.5)


def _cleanup_service_releases(service: Service) -> None:
    """Delete immutable Release rows before their protected ServiceRevision rows."""
    from deploy.models import Release

    releases = list(
        Release.objects.filter(service_id=service.pk).only("pk", "revision_id")
    )
    if not releases:
        return

    for release in releases:
        release.delete()
        logger.info(
            "Deleted Release '%s' for service '%s' before Service row cleanup.",
            release.pk,
            service.name,
        )


def cleanup_service_resources(service: Service) -> None:
    """Remove all Docker/log/volume resources owned by a Service, without deleting its DB row."""
    service_name = service.get_docker_service_name()
    _cancel_active_deployments_for_service(service)
    logger.info(
        "Cleaning Docker resources for service '%s' (%s)",
        service.name,
        service_name,
    )

    plan_platform = str(getattr(getattr(service, "plan", None), "platform", "") or "").strip().lower()
    from deployments.core.db_deployer import DB_PLATFORMS, DBDeployer

    if plan_platform in DB_PLATFORMS:
        if swarm_enabled():
            # Database Swarm removal is asynchronous. Wait for the task
            # containers to drain before touching their persistent volumes.
            try:
                SwarmRuntime().remove_service_group(str(service.pk))
            except Exception as exc:
                logger.exception(
                    "Failed cleaning DB Swarm services for service '%s'.",
                    service.name,
                )
                raise RuntimeError(
                    f"Failed to remove DB Swarm runtime for service '{service.name}'."
                ) from exc
        else:
            DBDeployer().remove(service_name, service_id=str(service.pk))
    elif swarm_enabled():
        try:
            SwarmRuntime().remove_service_group(str(service.pk))
        except Exception as exc:
            logger.exception(
                "Failed cleaning Docker Swarm services for service '%s'.",
                service.name,
            )
            raise RuntimeError(
                f"Failed to remove Swarm runtime for service '{service.name}'."
            ) from exc

    container = Container(name=service_name)
    if container.exists():
        raw = container.client.containers.get(service_name)
        labels = dict(getattr(raw, "labels", {}) or {})
        expected_service = str(service.pk)
        expected_deploy = str(getattr(service.selected_deploy, "pk", "") or "")
        managed = labels.get("managed-by") in {"django-paas-deployer", "passdeployer"}
        owns_service = managed and labels.get("service.id") == expected_service
        owns_selected_deploy = expected_deploy and labels.get("deployment.id") == expected_deploy
        if not (owns_service or owns_selected_deploy):
            raise RuntimeError(
                f"Refusing to delete service '{service.name}': "
                f"container '{service_name}' exists but is not owned by PassDeployer."
            )

        if container.is_running():
            logger.info("Stopping running container '%s'...", service_name)
            try:
                container.stop(timeout=10)
            except Exception:
                logger.exception(
                    "Failed to stop container '%s' (continuing with remove)",
                    service_name,
                )

        logger.info("Removing owned container '%s'...", service_name)
        try:
            # Container is the PassDeployer lifecycle adapter; it owns the
            # force=True Docker SDK call internally and exposes remove() with
            # no SDK-specific keyword arguments.
            container.remove()
        except Exception:
            logger.exception("Failed to remove owned container '%s'", service_name)
            raise

    _cleanup_service_cache_images(
        service,
        image_repository=(
            service_name
            if getattr(service, "plan", None)
            and getattr(service.plan, "plan_type", None) != PlanTypeChoices.DB
            else None
        ),
    )
    _cleanup_service_volumes(service)
    _cleanup_service_releases(service)


def delete_service_row_after_cleanup(service: Service) -> None:
    """Delete a Service row after an explicit resource cleanup pass.

    Normal ``Service.delete()`` calls still use the pre_delete cleanup signal.
    Ready App/application coordinators, which must preflight Docker cleanup before
    their database transaction, call this helper so the same cleanup is not
    executed a second time by the signal.
    """
    setattr(service, "_docker_cleanup_completed", True)
    service.delete()


class ServiceDeletionConflict(RuntimeError):
    """A Service changed to a state in which deletion must not proceed."""

    code = "service_deletion_conflict"


def delete_service_with_runtime_cleanup(service_id) -> None:
    """Delete a normal Service only after safe cleanup, before Django collects cascades.

    Release.revision uses PROTECT while ServiceRevision.service uses CASCADE.
    Django's deletion Collector checks that protected relation before emitting
    Service.pre_delete, so deleting Releases in that signal is too late. This
    operation performs the owned-resource cleanup (including Release deletion)
    under the lifecycle transaction lock, then deletes the now-unblocked row.
    """
    from django.db import transaction
    from deployments.core.state.locks import acquire_service_deployment_transaction_lock
    from services.lifecycle import bump_lifecycle

    blocked_statuses = {
        str(SERVICE_STATUS_CHOICES.QUEUED).lower(),
        str(SERVICE_STATUS_CHOICES.DEPLOYING).lower(),
        str(SERVICE_STATUS_CHOICES.STOPPING).lower(),
        str(SERVICE_STATUS_CHOICES.RUNNING).lower(),
        "queued",
        "deploying",
        "stopping",
        "running",
    }

    with transaction.atomic():
        with acquire_service_deployment_transaction_lock(service_id):
            # Lock only the Service row. selected_deploy is nullable, so
            # joining it into SELECT FOR UPDATE can fail on PostgreSQL's
            # nullable-outer-join restriction.
            service = Service.objects.select_for_update().get(pk=service_id)
            status_now = str(getattr(service, "status", "") or "").strip().lower()
            if status_now in blocked_statuses:
                raise ServiceDeletionConflict(
                    f"Service is '{status_now}'. Stop it before deleting the service."
                )

            generation = bump_lifecycle(service.pk, desired_state="deleted")
            service.lifecycle_generation = generation
            service.desired_state = "deleted"

            # This must finish before service.delete() starts Django's
            # deletion Collector; _cleanup_service_releases() removes the
            # Release rows that protect the ServiceRevision cascade.
            cleanup_service_resources(service)
            delete_service_row_after_cleanup(service)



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

def _cleanup_service_cache_images(service: Service, *, image_repository: str | None = None) -> dict:
    """Release local application images owned by one Service, including legacy tags.

    Native Swarm builds historically bypassed BuildCacheArtifact registration;
    ownership labels and exact service-repository matching also recover those tags.
    Image ownership labels provide a recovery path, but candidates are still
    checked against other service artifacts, base images and runtime containers.
    """
    from collections import defaultdict
    from deploy.build_cache import (
        BuildCacheArtifact,
        is_platform_application_image_ref,
        release_application_image_references,
    )
    from deploy.models import BaseRuntimeImage, Deploy
    from deployments.core.manager.client_manager import get_docker_client

    # Do not filter reclaimed_at: recover old rows whose metadata says
    # reclaimed even if Docker still has the image or its application tags.
    rows = list(
        BuildCacheArtifact.objects.filter(
            service_id=service.pk,
        ).values_list("image_id", "image_ref")
    )
    image_ids = {str(image_id) for image_id, _ref in rows if image_id}
    refs_by_image = defaultdict(set)
    for image_id, image_ref in rows:
        if image_id and image_ref:
            refs_by_image[str(image_id)].add(str(image_ref).strip())

    client = get_docker_client()
    list_images = getattr(client.images, "list", None)
    if callable(list_images):
        try:
            local_images = list_images(all=True)
        except TypeError:
            local_images = list_images()
        except Exception as exc:
            logger.exception(
                "Unable to enumerate Docker images while cleaning service '%s'.",
                service.pk,
            )
            raise RuntimeError(
                f"Unable to verify application images for service '{service.name}'."
            ) from exc

        owner_id = str(service.pk)
        for image in local_images or ():
            attrs = getattr(image, "attrs", {}) or {}
            config = attrs.get("Config") or {}
            labels = dict(config.get("Labels") or attrs.get("Labels") or {})
            label_owner = str(
                labels.get("io.passdeployer.service")
                or labels.get("passdeployer.service")
                or labels.get("service.id")
                or ""
            ).strip()
            image_id = str(getattr(image, "id", "") or "").strip()
            if not image_id:
                continue

            # Image labels are authoritative for modern builds. For legacy
            # unlabeled builds, an exact repository match to this Service's
            # canonical Docker name is also sufficient ownership evidence.
            owned_by_label = label_owner == owner_id
            image_tags = [
                str(tag).strip()
                for tag in (
                    getattr(image, "tags", None) or attrs.get("RepoTags") or []
                )
                if str(tag).strip()
                and str(tag).strip() != "<none>:<none>"
            ]
            owned_refs = set()
            for image_ref in image_tags:
                if owned_by_label and is_platform_application_image_ref(image_ref):
                    owned_refs.add(image_ref)
                if image_repository:
                    candidate = image_ref.split("@", 1)[0]
                    slash = candidate.rfind("/")
                    colon = candidate.rfind(":")
                    repository = candidate[:colon] if colon > slash else candidate
                    if repository == str(image_repository).strip():
                        owned_refs.add(image_ref)

            if not owned_refs:
                continue
            image_ids.add(image_id)
            refs_by_image[image_id].update(owned_refs)

    if not image_ids:
        return {
            "candidates": 0,
            "removed": 0,
            "retained": 0,
            "retained_image_ids": [],
        }

    # A recorded reference belonging to any other Service protects the image
    # regardless of the other row's reclaimed marker.
    other_refs = set(
        str(value)
        for value in BuildCacheArtifact.objects.filter(
            image_id__in=image_ids,
        )
        .exclude(service_id=service.pk)
        .values_list("image_id", flat=True)
        if value
    )
    protected_base_ids = set(
        str(value)
        for value in BaseRuntimeImage.objects.filter(
            image_id__in=image_ids
        ).values_list("image_id", flat=True)
        if value
    )

    # Cache metadata is not the only reference source. A different Service may
    # still point at the same image through a Deploy row, or an existing Swarm
    # service may be using a canonical tag. Protect those identities too.
    other_deployment_ids = set()
    other_deploy_refs = (
        Deploy.objects.exclude(service_id=service.pk)
        .exclude(image_ref="")
        .values_list("image_ref", flat=True)
    )
    for image_ref in other_deploy_refs:
        try:
            referenced = client.images.get(str(image_ref))
        except docker.errors.ImageNotFound:
            continue
        except Exception as exc:
            logger.exception(
                "Unable to verify another deployment image reference '%s' during cleanup.",
                image_ref,
            )
            raise RuntimeError(
                f"Unable to verify other deployment image references for service '{service.name}'."
            ) from exc
        referenced_id = str(getattr(referenced, "id", "") or "")
        if referenced_id in image_ids:
            other_deployment_ids.add(referenced_id)

    other_swarm_service_ids = set()
    services_collection = getattr(client, "services", None)
    list_services = getattr(services_collection, "list", None)
    if callable(list_services) and swarm_enabled():
        try:
            runtime_services = list_services()
        except Exception as exc:
            logger.exception(
                "Unable to enumerate Swarm service images while cleaning service '%s'.",
                service.pk,
            )
            raise RuntimeError(
                f"Unable to verify live Swarm image references for service '{service.name}'."
            ) from exc
        for runtime_service in runtime_services or ():
            attrs = getattr(runtime_service, "attrs", {}) or {}
            spec = attrs.get("Spec") or {}
            container_spec = (spec.get("TaskTemplate") or {}).get("ContainerSpec") or {}
            image_ref = str(container_spec.get("Image") or "").strip()
            if not image_ref:
                continue
            try:
                referenced = client.images.get(image_ref)
            except docker.errors.ImageNotFound:
                # The service may pin a digest that is not available locally.
                # Compare the exact tag text against candidate refs below too.
                image_ref_without_digest = image_ref.split("@", 1)[0]
                if not any(
                    image_ref == ref or image_ref_without_digest == ref
                    for refs in refs_by_image.values()
                    for ref in refs
                ):
                    continue
                raise RuntimeError(
                    f"Unable to verify live Swarm image reference '{image_ref}' during cleanup."
                )
            except Exception as exc:
                logger.exception(
                    "Unable to inspect live Swarm image reference '%s' during cleanup.",
                    image_ref,
                )
                raise RuntimeError(
                    f"Unable to verify live Swarm image references for service '{service.name}'."
                ) from exc
            referenced_id = str(getattr(referenced, "id", "") or "")
            if referenced_id in image_ids:
                other_swarm_service_ids.add(referenced_id)

    running_ids = set()
    # Stopped containers retain image references too. Protect them from
    # cleanup just like running containers; Docker will otherwise reject a
    # non-force image removal or leave a dangling historical dependency.
    for container in client.containers.list(all=True):
        # Prefer the image ID returned in Container.attrs; container.image
        # performs another inspect and can fail on a stale missing image.
        image_id = str((getattr(container, "attrs", {}) or {}).get("Image") or "")
        if image_id:
            running_ids.add(image_id)

    protected_ids = (
        other_refs
        | protected_base_ids
        | other_deployment_ids
        | other_swarm_service_ids
        | running_ids
    )
    removed_count = 0
    for image_id in sorted(image_ids - protected_ids):
        ok, detail = release_application_image_references(
            image_id,
            refs_by_image.get(image_id, ()),
            owner_service_ids=(str(service.pk),),
            client=client,
        )
        if ok:
            removed_count += 1
            logger.info(
                "Released application image '%s' for service '%s': %s",
                image_id,
                service.name,
                detail,
            )
            continue

        logger.error(
            "Failed to release application image '%s' for deleted service '%s': %s",
            image_id,
            service.name,
            detail,
        )
        raise RuntimeError(
            f"Failed to remove application image(s) for service '{service.name}': {detail}"
        )

    retained_ids = sorted(image_ids & protected_ids)
    return {
        "candidates": len(image_ids),
        "removed": removed_count,
        "retained": len(retained_ids),
        "retained_image_ids": retained_ids,
    }


def _cleanup_service_volumes(service: Service) -> None:
    """
    With exclusive ownership, every volume with service_id == this service
    is deleted (Docker volume + DB row). There is no multi-service sharing.
    """
    volumes = list(Volume.objects.filter(service_id=service.pk))

    for volume in volumes:
        # New resources use the canonical Docker identity derived from the
        # registry row. Older catalog/Compose installs may have persisted the
        # generated DB name directly as the Docker name. Resolve both forms.
        canonical_name = volume.get_docker_volume_name()
        stored_name = str(getattr(volume, "name", "") or "").strip()
        service_id_text = str(service.pk).replace("-", "").lower()
        legacy_prefixes = (
            f"cat-{service_id_text[:8]}-",
            f"dv-{service_id_text[:8]}-",
        )
        is_legacy_stored_name = (
            any(stored_name.startswith(prefix) for prefix in legacy_prefixes)
            if stored_name
            else False
        )
        ordered_names = (
            (stored_name, canonical_name)
            if is_legacy_stored_name
            else (canonical_name, stored_name)
        )
        candidate_names = tuple(
            dict.fromkeys(
                name
                for name in ordered_names
                if name
                and (
                    name == canonical_name
                    or (
                        name == stored_name
                        and is_legacy_stored_name
                    )
                )
            )
        )
        try:
            docker_volume = None
            docker_name = ""
            raw_volume = None
            for candidate in candidate_names:
                application_id = dict(getattr(service, "source_config", {}) or {}).get("application_instance")
                probe = DockerVolume(
                    candidate,
                    require_managed=True,
                    volume_id=str(volume.pk),
                    user_id=str(volume.user_id),
                    service_id=str(service.pk),
                    application_id=str(application_id or ""),
                )
                try:
                    raw = probe.client.volumes.get(candidate)
                except docker.errors.NotFound:
                    continue
                docker_volume = probe
                docker_name = candidate
                raw_volume = raw
                break

            if raw_volume is not None:
                labels = dict(getattr(raw_volume, "attrs", {}).get("Labels") or {})
                from deployments.core.volume_storage import docker_volume_matches_registry
                application_id = dict(getattr(service, "source_config", {}) or {}).get("application_instance")
                if not docker_volume_matches_registry(
                    raw_volume, volume, service_id=service.pk, application_id=application_id
                ):
                    raise RuntimeError(
                        f"Refusing to remove Docker volume '{docker_name}' "
                        f"(registry='{stored_name}', canonical='{canonical_name}'): "
                        "managed, volume, user, and service ownership labels must match the registry."
                    )
                ownership_proof = "managed-volume-user-service-labels"
                _remove_owned_docker_volume(
                    service,
                    docker_volume,
                    docker_name,
                )
                setattr(volume, "_docker_cleanup_completed", True)
                logger.info(
                    "Docker volume '%s' for service '%s' passed ownership proof '%s'.",
                    docker_name,
                    service.name,
                    ownership_proof,
                )
                logger.info(
                    "Removed Docker volume '%s' for deleted service '%s' (docker=%s).",
                    volume.name,
                    service.name,
                    docker_name,
                )
        except docker.errors.NotFound:
            pass
        except Exception:
            logger.exception(
                "Failed removing Docker volume '%s'; DB record will be retained to prevent invisible storage drift.",
                volume.name,
            )
            raise

        volume.delete()
        logger.info(
            "Deleted Volume record '%s' owned by service '%s'.",
            volume.name,
            service.name,
        )


@receiver(pre_delete, sender=Volume)
def cleanup_volume_on_delete(sender, instance: Volume, **kwargs):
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


@receiver(post_delete, sender=PrivateNetwork)
def cleanup_network_on_delete(sender, instance: PrivateNetwork, **kwargs):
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


@receiver(pre_delete, sender=ServiceRevision)
def cleanup_revision_artifact_on_delete(sender, instance: ServiceRevision, **kwargs):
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


def _cleanup_service_log_records(service_id):
    """Delete service-scoped logs stored in the separate deployment-log DB."""
    from django.conf import settings
    from django.db import transaction
    from deploy.models import DeployLog
    from logs.models import (
        LogUsageDaily,
        ServiceLogEntry,
        ServiceLogStream,
        ServiceLogUsage,
    )

    alias = getattr(settings, "DEPLOYMENT_LOG_DB_ALIAS", None) or "default"
    sid = str(service_id)
    deleted = {}

    with transaction.atomic(using=alias):
        for name, model in (
            ("deployment_logs", DeployLog),
            ("runtime_log_entries", ServiceLogEntry),
            ("runtime_log_streams", ServiceLogStream),
            ("runtime_log_usage", ServiceLogUsage),
            ("runtime_log_daily_usage", LogUsageDaily),
        ):
            deleted[name] = int(
                model.objects.using(alias).filter(service_id=sid).delete()[0]
            )

    return deleted


@receiver(post_delete, sender=Service)
def cleanup_service_external_state(sender, instance: Service, **kwargs):
    """
    Remove service-owned data that cannot be handled by the primary DB cascade.

    DeployLog and runtime logs intentionally use scalar service ids because they
    live on a separate database. Revision artifacts live in file storage and
    are handled by ServiceRevision.pre_delete.
    """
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
