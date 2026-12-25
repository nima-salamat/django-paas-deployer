"""Base runtime image registry and resolver for application deployments.

Base images contain only operator-owned runtime/tooling layers. Application
sources and tenant dependencies are intentionally never copied into them.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import shlex
import re
import socket
import tarfile
import time
import uuid
from datetime import timedelta
from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.utils import timezone

from .models import BaseRuntimeImage, BaseRuntimeImageLease
from deployments.core.manager.client_manager import get_docker_client
from deployments.core.manager.image_manager import Image
from deployments.common.docker_identity import canonical_image_ref, canonical_image_tag
from deployments.build.base_image_specs import (
    BaseImageSpec,
    _docker_mirror,
    _dockerfile_with_fingerprint,
    _go,
    _host_key,
    _legacy_php,
    _nginx,
    _node,
    _normalize_version,
    _operator_package_mirror,
    _php,
    _python,
    _spec_fingerprint,
    _tag_token,
    logical_key,
    make_specs,
)

from deployments.build.base_image_leases import (
    acquire_base_image_leases,
    release_base_image_leases,
    release_stale_base_image_leases,
)


logger = logging.getLogger(__name__)

_PUBLIC_DEFAULT_DOCKER = "docker.io"

# Keep the producer's destination explicit. The base-image worker is the only
# consumer of this queue; application workers wait synchronously for its result.
BASE_IMAGE_TASK_QUEUE = "base-images"














def deployment_phase_remaining_seconds(deployment_or_id, *, now=None) -> int | None:
    """Return remaining seconds for the deployment's current lifecycle phase."""
    from core.settings_service import base_image_build_timeout_minutes, deploy_timeout_minutes
    from .models import Deploy
    deploy = deployment_or_id
    if not hasattr(deploy, "lifecycle_phase_deadline"):
        deploy = Deploy.objects.filter(pk=deployment_or_id).first()
    if deploy is None:
        return None
    now = now or timezone.now()
    deadline = deploy.lifecycle_phase_deadline(
        base_timeout_minutes=base_image_build_timeout_minutes(),
        application_timeout_minutes=deploy_timeout_minutes(),
        now=now,
    )
    if deadline is None:
        return None
    return max(0, int((deadline - now).total_seconds()))

def mark_base_image_phase_started(deployment_id: str | None):
    """Start a deployment's dedicated base-image budget without resetting it."""
    if not deployment_id:
        return None
    from .models import Deploy
    now = timezone.now()
    with transaction.atomic():
        deploy = Deploy.objects.select_for_update().filter(pk=deployment_id).first()
        if deploy is None:
            return None
        started = deploy.base_image_wait_started_at or now
        deploy.stage = "base_image"
        deploy.base_image_wait_started_at = started
        deploy.base_image_ready_at = None
        deploy.application_started_at = None
        deploy.status_message = "Waiting for the required base runtime image."
        deploy.save(update_fields=[
            "stage", "base_image_wait_started_at", "base_image_ready_at",
            "application_started_at", "status_message", "updated_at",
        ])
        return started

def mark_application_phase_started(deployment_id: str | None):
    """Start a fresh application timeout after base-image resolution."""
    if not deployment_id:
        return None
    from .models import Deploy
    now = timezone.now()
    with transaction.atomic():
        deploy = Deploy.objects.select_for_update().filter(pk=deployment_id).first()
        if deploy is None:
            return None
        if deploy.base_image_wait_started_at:
            deploy.base_image_ready_at = now
        deploy.application_started_at = now
        if str(deploy.stage or "").strip().lower() == "base_image":
            deploy.stage = "starting"
        deploy.save(update_fields=[
            "base_image_ready_at", "application_started_at", "stage", "updated_at",
        ])
        return now














def _core_settings():
    try:
        from core.models import CoreSettings
        return CoreSettings.load()
    except Exception:
        return None


def base_image_settings() -> dict[str, bool]:
    try:
        from core.settings_service import (
            base_images_auto_build,
            base_images_auto_register_existing,
            base_images_enabled,
            base_images_retain_after_deploy,
        )
        return {
            "enabled": base_images_enabled(),
            "auto_build": base_images_auto_build(),
            "retain_after_deploy": base_images_retain_after_deploy(),
            "auto_register_existing": base_images_auto_register_existing(),
        }
    except Exception:
        return {
            "enabled": True,
            "auto_build": True,
            "retain_after_deploy": True,
            "auto_register_existing": True,
        }


def _docker_image_exists(ref: str) -> bool:
    client = get_docker_client()
    try:
        client.images.get(ref)
        return True
    except Exception:
        return False


def _tar_for_dockerfile(text: str) -> io.BytesIO:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        payload = text.encode("utf-8")
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(payload)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(payload))
    stream.seek(0)
    return stream


def _build_spec(
    spec: BaseImageSpec,
    *,
    build_policy: dict[str, Any] | None = None,
    force_rebuild: bool = False,
    on_output=None,
    ownership_check=None,
    timeout_seconds: float | None = None,
):
    from deployments.common.resource_policy import resolve_build_policy

    effective_policy = resolve_build_policy(build_policy)
    logger.info("Building base runtime image %s from %s", spec.image_ref, spec.source_image)
    fingerprint = _spec_fingerprint(spec)
    image = Image(
        spec.repository,
        spec.tag,
        _dockerfile_with_fingerprint(spec, fingerprint),
        _tar_for_dockerfile(_dockerfile_with_fingerprint(spec, fingerprint)),
        build_resource_policy=effective_policy,
        build_resource_policy_source="server_owned_base_image",
        build_scope="base_image",
        build_options={"pull": True, "no_cache": bool(force_rebuild)},
        build_labels={
            "io.passdeployer.base-runtime": f"{spec.logical_runtime}:{spec.version}:{spec.variant}",
            **(
                {"passdeployer.test_run": os.environ["PASSDEPLOYER_TEST_RUN_ID"]}
                if os.environ.get("PASSDEPLOYER_TEST_RUN_ID")
                else {}
            ),
        },
        deployment_id=f"base:{spec.image_ref}",
    )
    return image.create(
        on_build_output=on_output,
        ownership_check=ownership_check,
        timeout_seconds=timeout_seconds,
    )

def _spec_for_record(row: BaseRuntimeImage) -> BaseImageSpec:
    runtime = str(row.logical_runtime or "").lower()
    version = str(row.runtime_version or "")
    variant = str(row.variant or "default")
    if runtime == "php":
        if variant == "apache":
            return _php(version)
        if variant == "apache-root":
            return _legacy_php(version, public_root=False)
        if variant == "apache-public":
            return _legacy_php(version, public_root=True)
        raise ValueError(f"Unsupported PHP base-image variant '{variant}'")
    if runtime == "python":
        return _python(version)
    if runtime == "node":
        return _node(version)
    if runtime == "nginx":
        return _nginx(version)
    if runtime == "go":
        return _go(version)
    raise ValueError(f"Unsupported base runtime '{runtime}'")


def _get_local_base_image(image_ref: str):
    """Return the local Docker image for a base-image reference, if present."""
    try:
        return get_docker_client().images.get(image_ref)
    except Exception:
        return None


def _local_image_matches_fingerprint(image_ref: str, fingerprint: str) -> bool:
    """Return true only when the local image carries the expected definition label."""
    image = _get_local_base_image(image_ref)
    if image is None:
        return False
    labels = ((getattr(image, "attrs", {}) or {}).get("Config") or {}).get("Labels") or {}
    return labels.get("io.passdeployer.base-definition") == fingerprint


def _can_use_compatible_local_base_image(
    row: BaseRuntimeImage,
    fingerprint: str,
    *,
    local_exists: bool,
    local_compatible: bool,
    local_image_id: str = "",
    recorded_image_definition_matches: bool = False,
) -> bool:
    """Accept a labelled match or an exact, previously recorded local image ID.

    The separate recorded_definition flag is captured before updating a registry
    row for a pending definition change. This prevents a last-known-good image
    from being mistaken for a newly requested definition.
    """
    recorded_image_matches = bool(
        recorded_image_definition_matches
        and str(getattr(row, "image_id", "") or "")
        and local_image_id
        and str(getattr(row, "image_id", "")) == str(local_image_id)
    )
    return bool(
        local_exists
        and (local_compatible or recorded_image_matches)
        and row.definition_fingerprint == fingerprint
    )

def _can_use_last_known_good_local_base_image(
    row: BaseRuntimeImage,
    *,
    local_image,
    expected_runtime: str,
) -> bool:
    """Use an existing local artifact while a renewal is pending or failed.

    Prefer the exact last-known-good image id or the explicit runtime label.
    For older operator-owned images that predate labels, the exact registry
    reference is still a valid local fallback while the row is not READY.
    """
    if local_image is None:
        return False
    local_image_id = str(getattr(local_image, "id", "") or "")
    if row.image_id and local_image_id == str(row.image_id):
        return True
    labels = ((getattr(local_image, "attrs", {}) or {}).get("Config") or {}).get("Labels") or {}
    if labels.get("io.passdeployer.base-runtime") == expected_runtime:
        return True
    return row.status in {
        BaseRuntimeImage.Status.PENDING,
        BaseRuntimeImage.Status.BUILDING,
        BaseRuntimeImage.Status.FAILED,
    }
def request_base_runtime_image_build(
    base_image_id,
    *,
    force_rebuild: bool = False,
    deployment_id: str | None = None,
) -> dict[str, Any]:
    """Queue a base-image build through the canonical Celery lifecycle.

    This is the single operator/manual request path. It never calls Docker
    build from HTTP and never replaces an active owner.
    """
    from deployments.celery.tasks import build_base_runtime_image
    from deployments.common.resource_policy import resolve_build_policy

    with transaction.atomic():
        row = BaseRuntimeImage.objects.select_for_update().get(pk=base_image_id)
        if not row.enabled:
            raise RuntimeError(
                f"Base runtime image {row.logical_runtime}:{row.runtime_version}:{row.variant} is disabled."
            )
        # Legacy PHP rows are compatibility records. Prefer the canonical
        # apache row when one exists; otherwise safely normalize an inactive
        # legacy row before queuing a new canonical build.
        if str(row.logical_runtime).lower() == "php" and row.variant in {"apache-root", "apache-public"}:
            canonical = (
                BaseRuntimeImage.objects.select_for_update()
                .filter(
                    logical_runtime="php",
                    runtime_version=row.runtime_version,
                    variant="apache",
                    architecture=row.architecture,
                    docker_host=row.docker_host,
                )
                .first()
            )
            active_leases = row.leases.filter(released_at__isnull=True).exists()
            if canonical is not None and canonical.pk != row.pk:
                if row.status == BaseRuntimeImage.Status.BUILDING or row.build_task_id or active_leases:
                    if force_rebuild:
                        canonical.rebuild_requested = True
                        canonical.rebuild_requested_at = timezone.now()
                        canonical.save(update_fields=["rebuild_requested", "rebuild_requested_at", "updated_at"])
                    return {
                        "queued": False,
                        "coalesced": True,
                        "waiting": row.status == BaseRuntimeImage.Status.BUILDING,
                        "task_id": canonical.build_task_id,
                        "rebuild_requested": bool(canonical.rebuild_requested),
                        "image_ref": canonical.image_ref,
                    }
                row.status = BaseRuntimeImage.Status.DISABLED
                row.enabled = False
                row.rebuild_requested = False
                row.last_error = f"Legacy PHP identity superseded by {canonical.image_ref}."
                row.last_error_details = {
                    "stage": "base_image",
                    "superseded_by": canonical.image_ref,
                    "legacy_image_ref": row.image_ref,
                    "safe_to_remove_after_release": True,
                }
                row.save(update_fields=[
                    "status", "enabled", "rebuild_requested", "last_error",
                    "last_error_details", "updated_at",
                ])
                row = canonical
            elif not active_leases and row.status != BaseRuntimeImage.Status.BUILDING and not row.build_task_id:
                row.variant = "apache"
                spec = _php(str(row.runtime_version))
                row.source_image = spec.source_image
                row.image_repository = spec.repository
                row.image_tag = spec.tag
                row.image_ref = spec.image_ref
                row.definition_fingerprint = ""
                row.status = BaseRuntimeImage.Status.PENDING
                row.image_id = ""
                row.image_digest = ""
                row.save(update_fields=[
                    "variant", "source_image", "image_repository", "image_tag",
                    "image_ref", "definition_fingerprint", "status", "image_id",
                    "image_digest", "updated_at",
                ])

        spec = _spec_for_record(row)
        fingerprint = _spec_fingerprint(spec)
        if row.status == BaseRuntimeImage.Status.BUILDING:
            if force_rebuild and not row.rebuild_requested:
                row.rebuild_requested = True
                row.rebuild_requested_at = timezone.now()
                row.save(update_fields=["rebuild_requested", "rebuild_requested_at", "updated_at"])
            return {
                "queued": False, "coalesced": True, "waiting": True,
                "task_id": row.build_task_id,
                "rebuild_requested": bool(row.rebuild_requested),
                "image_ref": row.image_ref,
            }
        if (
            not force_rebuild
            and not row.rebuild_requested
            and row.definition_fingerprint == fingerprint
            and _local_image_matches_fingerprint(row.image_ref, fingerprint)
        ):
            if row.status != BaseRuntimeImage.Status.READY:
                _mark_local_image_ready(row, expected_fingerprint=fingerprint)
            return {
                "queued": False, "cache_hit": True, "waiting": False,
                "task_id": "", "image_ref": row.image_ref,
            }

        task_id = f"base-image-{row.pk}-{uuid.uuid4()}"
        requested_force = bool(force_rebuild or row.rebuild_requested)
        row.status = BaseRuntimeImage.Status.BUILDING
        row.build_task_id = task_id
        row.build_owner_deployment_id = str(deployment_id or "")[:255]
        row.definition_fingerprint = fingerprint
        row.rebuild_requested = False
        row.rebuild_requested_at = None
        row.build_started_at = timezone.now()
        row.build_completed_at = None
        row.last_error = ""
        row.last_error_details = {}
        row.save(update_fields=[
            "status", "build_task_id", "build_owner_deployment_id",
            "definition_fingerprint", "rebuild_requested", "rebuild_requested_at",
            "build_started_at", "build_completed_at", "last_error",
            "last_error_details", "updated_at",
        ])
    try:
        effective_policy = resolve_build_policy(None)
        logger.info(
            "Publishing operator base-image build task task_id=%s image=%s queue=%s deployment=%s",
            task_id,
            spec.image_ref,
            BASE_IMAGE_TASK_QUEUE,
            str(deployment_id or ""),
        )
        published = build_base_runtime_image.apply_async(
            args=[str(row.pk)],
            kwargs={"force_rebuild": requested_force, "build_policy": effective_policy},
            task_id=task_id,
            queue=BASE_IMAGE_TASK_QUEUE,
            routing_key=BASE_IMAGE_TASK_QUEUE,
        )
        logger.info(
            "Published operator base-image build task requested_id=%s broker_task_id=%s image=%s queue=%s",
            task_id,
            getattr(published, "id", None),
            spec.image_ref,
            BASE_IMAGE_TASK_QUEUE,
        )
    except Exception as exc:
        logger.exception(
            "Failed to publish operator base-image build task task_id=%s image=%s queue=%s",
            task_id,
            spec.image_ref,
            BASE_IMAGE_TASK_QUEUE,
        )
        BaseRuntimeImage.objects.filter(
            pk=row.pk, status=BaseRuntimeImage.Status.BUILDING, build_task_id=task_id
        ).update(
            status=BaseRuntimeImage.Status.PENDING, build_task_id="",
            build_owner_deployment_id="", build_completed_at=timezone.now(),
            last_error=str(exc),
            last_error_details={
                "stage": "base_image_dispatch", "base_image_ref": spec.image_ref,
                "resource_policy_source": "server_owned", "retry_pending": False,
                "docker_api_reached": False, "exception_type": type(exc).__name__,
                "technical_message": str(exc) or type(exc).__name__,
            },
            updated_at=timezone.now(),
        )
        raise
    return {
        "queued": True, "cache_hit": False, "waiting": False,
        "task_id": task_id, "rebuild_requested": False,
        "image_ref": spec.image_ref,
    }
def build_registered_base_image(
    base_image_id,
    *,
    task_id: str | None = None,
    force_rebuild: bool = False,
    build_policy: dict[str, Any] | None = None,
) -> None:
    """Build one registry row while keeping retry state non-terminal.

    Celery owns the distinction between an intermediate failed attempt and
    final exhaustion. This helper never writes FAILED for a transient attempt.
    """
    from django.db import transaction
    from deployments.common.resource_policy import resolve_build_policy

    effective_policy = resolve_build_policy(build_policy)
    with transaction.atomic():
        row = BaseRuntimeImage.objects.select_for_update().get(pk=base_image_id)
        spec = _spec_for_record(row)
        fingerprint = _spec_fingerprint(spec)
        if task_id and row.status in {
            BaseRuntimeImage.Status.BUILDING,
            BaseRuntimeImage.Status.READY,
            BaseRuntimeImage.Status.FAILED,
        } and row.build_task_id and row.build_task_id != task_id:
            logger.warning(
                "Skipping superseded base-image task task_id=%s image_id=%s current_owner=%s status=%s",
                task_id, base_image_id, row.build_task_id, row.status,
            )
            return
        if task_id and row.status in {
            BaseRuntimeImage.Status.READY,
            BaseRuntimeImage.Status.FAILED,
        } and not row.build_task_id:
            logger.info(
                "Skipping base-image task because registry row is already terminal task_id=%s image_id=%s status=%s",
                task_id, base_image_id, row.status,
            )
            return
        if row.status == BaseRuntimeImage.Status.BUILDING and row.build_task_id:
            if task_id and row.build_task_id != task_id:
                return
        elif (
            row.status == BaseRuntimeImage.Status.READY
            and not row.rebuild_requested
            and not force_rebuild
            and row.definition_fingerprint == fingerprint
        ):
            return

        continuing_build = bool(
            task_id
            and row.status == BaseRuntimeImage.Status.BUILDING
            and str(row.build_task_id or "") == str(task_id)
        )
        owner_task_id = task_id or row.build_task_id or str(uuid.uuid4())
        owner_deployment_id = str(row.build_owner_deployment_id or "")
        requested_force_rebuild = bool(force_rebuild or row.rebuild_requested)
        pending_details = dict(row.last_error_details or {})
        preserved_pending = {
            key: pending_details[key]
            for key in (
                "rebuild_pending",
                "rebuild_after_current",
                "pending_definition_fingerprint",
                "pending_image_ref",
                "pending_source_image",
                "pending_image_repository",
                "pending_image_tag",
            )
            if key in pending_details
        }
        if row.rebuild_requested:
            preserved_pending["rebuild_after_current"] = True
        row.status = BaseRuntimeImage.Status.BUILDING
        row.build_task_id = owner_task_id
        row.build_owner_deployment_id = owner_deployment_id
        row.definition_fingerprint = fingerprint
        row.rebuild_requested = False
        row.build_started_at = row.build_started_at if continuing_build and row.build_started_at else timezone.now()
        row.build_completed_at = None
        row.last_error = ""
        row.last_error_details = preserved_pending
        row.save(update_fields=[
            "status", "build_task_id", "build_owner_deployment_id",
            "definition_fingerprint", "rebuild_requested",
            "build_started_at", "build_completed_at", "last_error",
            "last_error_details", "updated_at",
        ])

    try:
        def _assert_db_owner() -> None:
            if not task_id:
                return
            current = (
                BaseRuntimeImage.objects.filter(pk=base_image_id)
                .values("build_task_id", "build_started_at")
                .first()
                or {}
            )
            if str(current.get("build_task_id") or "") != str(task_id):
                from deployments.common.exceptions import StaleDeploymentWorkerError
                raise StaleDeploymentWorkerError(
                    "Base-image build ownership was superseded by another task or monitor recovery.",
                    details={
                        "base_image_id": str(base_image_id),
                        "task_id": str(task_id),
                        "current_task_id": str(current.get("build_task_id") or ""),
                    },
                )
            started = current.get("build_started_at")
            if started is not None:
                from core.settings_service import base_image_build_timeout_minutes
                if (timezone.now() - started).total_seconds() >= base_image_build_timeout_minutes() * 60:
                    raise TimeoutError(
                        "Base-image build exceeded the dedicated "
                        f"{base_image_build_timeout_minutes()}-minute lifecycle budget."
                    )

        _build_spec(
            spec,
            build_policy=effective_policy,
            force_rebuild=requested_force_rebuild,
            ownership_check=_assert_db_owner,
            timeout_seconds=max(
                0.1,
                (
                    timedelta(minutes=__import__("core.settings_service", fromlist=["base_image_build_timeout_minutes"]).base_image_build_timeout_minutes())
                    - (timezone.now() - row.build_started_at)
                ).total_seconds()
                if row.build_started_at
                else __import__("core.settings_service", fromlist=["base_image_build_timeout_minutes"]).base_image_build_timeout_minutes() * 60,
            ),
        )
        _assert_db_owner()
        client = get_docker_client()
        img = client.images.get(spec.image_ref)
        with transaction.atomic():
            row = BaseRuntimeImage.objects.select_for_update().get(pk=base_image_id)
            if task_id and str(row.build_task_id or "") != str(task_id):
                raise RuntimeError(
                    "Base-image build ownership changed before READY state could be committed."
                )
            requested_by_deployment = str(row.build_owner_deployment_id or "")
            pending_details = dict(row.last_error_details or {})
            rebuild_after_success = bool(
                row.rebuild_requested
                or pending_details.get("rebuild_pending")
                or pending_details.get("rebuild_after_current")
            )
            row.status = BaseRuntimeImage.Status.READY
            row.image_id = getattr(img, "id", "") or ""
            attrs = getattr(img, "attrs", {}) or {}
            digests = attrs.get("RepoDigests") or []
            row.image_digest = str(digests[0]) if digests else ""
            row.definition_fingerprint = _spec_fingerprint(spec)
            row.build_completed_at = timezone.now()
            row.build_count = (row.build_count or 0) + 1
            row.build_task_id = ""
            row.build_owner_deployment_id = ""
            row.last_error = ""
            row.last_error_details = {}
            row.save(update_fields=[
                "status", "image_id", "image_digest", "definition_fingerprint",
                "build_completed_at", "build_count", "build_task_id",
                "build_owner_deployment_id", "last_error", "last_error_details",
                "updated_at",
            ])
        if rebuild_after_success:
            try:
                pending_fp = pending_details.get("pending_definition_fingerprint")
                pending_ref = pending_details.get("pending_image_ref")
                if pending_fp and pending_ref:
                    row.variant = "apache" if row.logical_runtime == "php" else row.variant
                    row.source_image = pending_details.get("pending_source_image") or row.source_image
                    row.image_repository = pending_details.get("pending_image_repository") or row.image_repository
                    row.image_tag = pending_details.get("pending_image_tag") or row.image_tag
                    row.image_ref = pending_ref
                    row.definition_fingerprint = pending_fp
                    row.status = BaseRuntimeImage.Status.PENDING
                    row.image_id = ""
                    row.image_digest = ""
                row.rebuild_requested = False
                row.rebuild_requested_at = None
                row.save(update_fields=[
                    "variant", "source_image", "image_repository", "image_tag",
                    "image_ref", "definition_fingerprint", "status", "image_id",
                    "image_digest", "rebuild_requested", "rebuild_requested_at",
                    "last_error_details", "updated_at",
                ])
                request_base_runtime_image_build(
                    row.pk,
                    force_rebuild=not bool(pending_fp),
                    deployment_id=None,
                )
            except Exception:
                logger.exception("Failed to queue requested post-build base-image renewal for %s.", row.image_ref)
        if requested_by_deployment:
            try:
                settings = base_image_settings()
                if not settings["retain_after_deploy"]:
                    active = BaseRuntimeImageLease.objects.filter(
                        base_image=row, released_at__isnull=True
                    ).exists()
                    if not active:
                        get_docker_client().images.remove(spec.image_ref, force=False)
                        BaseRuntimeImage.objects.filter(pk=row.pk).update(
                            status=BaseRuntimeImage.Status.PENDING,
                            image_id="", image_digest="", updated_at=timezone.now(),
                        )
            except Exception as cleanup_exc:
                logger.warning(
                    "Could not cleanup unretained deployment-owned base %s: %s",
                    spec.image_ref, cleanup_exc,
                )
    except Exception as exc:
        details = dict(getattr(exc, "details", {}) or {})
        details.update({
            "stage": "base_image",
            "base_image_ref": spec.image_ref,
            "resource_policy_source": "server_owned",
            "resource_policy_complete": all(
                key in effective_policy
                for key in ("cpu", "memory_mb", "pids_limit", "shm_size_mb", "mode")
            ),
            "retry_pending": None,
            "exception_type": type(exc).__name__,
            "technical_message": str(exc) or type(exc).__name__,
        })
        failure_filter = {
            "pk": base_image_id,
            "status": BaseRuntimeImage.Status.BUILDING,
        }
        if task_id:
            failure_filter["build_task_id"] = str(task_id)
        updated = BaseRuntimeImage.objects.filter(**failure_filter).update(
            last_error=str(exc),
            last_error_details=details,
            build_completed_at=None,
            updated_at=timezone.now(),
        )
        if updated:
            logger.exception(
                "Base-image build attempt failed ref=%s exception=%s; Celery decides terminal state.",
                spec.image_ref, type(exc).__name__,
            )
        else:
            logger.info(
                "Ignoring failure metadata from superseded base-image task id=%s ref=%s.",
                task_id, spec.image_ref,
            )
        raise


def _check_base_image_waiter(*, cancel_check=None, ownership_check=None) -> None:
    """Keep a deployment's own cancellation and fencing active while it waits."""
    if ownership_check is not None:
        ownership_check()
    if cancel_check is None:
        return
    requested = cancel_check()
    if not requested:
        return
    from deployments.common.exceptions import DeploymentCancelled
    timed_out = str(requested).strip().lower() == "timeout"
    raise DeploymentCancelled(
        "Deployment timed out while waiting for a shared base-image build."
        if timed_out else "Deployment was cancelled while waiting for a shared base-image build.",
        stage="timeout" if timed_out else "cancelled",
        code="DEPLOYMENT_TIMEOUT" if timed_out else "DEPLOYMENT_CANCELLED",
        details={"operation": "base_image_wait"},
    )


def _wait_for_existing_build(
    row_id,
    image_ref: str,
    timeout: int | None = None,
    *,
    cancel_check=None,
    ownership_check=None,
) -> bool:
    """Wait for DB READY, but stop promptly on cancellation or a dead Celery task."""
    if timeout is None:
        from core.settings_service import base_image_timeout_minutes
        timeout = base_image_timeout_minutes() * 60
    deadline = time.monotonic() + max(0, int(timeout))
    while time.monotonic() < deadline:
        _check_base_image_waiter(
            cancel_check=cancel_check,
            ownership_check=ownership_check,
        )
        current = BaseRuntimeImage.objects.filter(pk=row_id).values(
            "status", "image_ref", "build_task_id"
        ).first()
        if not current:
            return False
        status = current["status"]
        if status == BaseRuntimeImage.Status.READY:
            return _docker_image_exists(image_ref)
        if status in {BaseRuntimeImage.Status.FAILED, BaseRuntimeImage.Status.DISABLED}:
            return False
        task_id = str(current.get("build_task_id") or "")
        if status != BaseRuntimeImage.Status.BUILDING or not task_id:
            # There is no live build owner to wait for.
            return False

        # A revoked/failed task can leave a stale BUILDING row when a worker is
        # terminated outside the normal Celery failure handler. Observe the
        # task result and release this waiter rather than sleeping to timeout.
        try:
            from celery import current_app
            task_state = str(current_app.AsyncResult(task_id).state or "").upper()
        except Exception:
            task_state = ""
        if task_state in {"FAILURE", "REVOKED", "SUCCESS"}:
            message = (
                f"Base-image builder task ended in Celery state {task_state} "
                "before the image registry reached READY."
            )
            updated = BaseRuntimeImage.objects.filter(
                pk=row_id,
                status=BaseRuntimeImage.Status.BUILDING,
                build_task_id=task_id,
            ).update(
                status=BaseRuntimeImage.Status.FAILED,
                build_task_id="",
                build_owner_deployment_id="",
                last_error=message,
                last_error_details={
                    "stage": "base_image",
                    "exception_type": "BaseImageTaskTerminated",
                    "technical_message": message,
                    "retry_pending": False,
                    "base_image_ref": image_ref,
                    "celery_state": task_state,
                },
                build_completed_at=timezone.now(),
                updated_at=timezone.now(),
            )
            if updated:
                return False
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))

    _check_base_image_waiter(
        cancel_check=cancel_check,
        ownership_check=ownership_check,
    )
    current = BaseRuntimeImage.objects.filter(pk=row_id).values("status").first()
    return bool(
        current
        and current["status"] == BaseRuntimeImage.Status.READY
        and _docker_image_exists(image_ref)
    )

def _mark_local_image_ready(
    row: BaseRuntimeImage,
    *,
    expected_fingerprint: str,
) -> bool:
    """Adopt a local image only when its operator definition fingerprint matches."""
    if not _docker_image_exists(row.image_ref):
        return False
    try:
        img = get_docker_client().images.get(row.image_ref)
        attrs = getattr(img, "attrs", {}) or {}
        labels = ((attrs.get("Config") or {}).get("Labels") or {})
        if labels.get("io.passdeployer.base-definition") != expected_fingerprint:
            logger.info(
                "Refusing unlabelled/stale local base image %s; expected fingerprint=%s",
                row.image_ref, expected_fingerprint,
            )
            return False
        digests = attrs.get("RepoDigests") or []
        row.status = BaseRuntimeImage.Status.READY
        row.image_id = getattr(img, "id", "") or ""
        row.image_digest = str(digests[0]) if digests else ""
        row.definition_fingerprint = expected_fingerprint
        row.last_error = ""
        row.last_error_details = {}
        row.save(update_fields=[
            "status", "image_id", "image_digest", "definition_fingerprint",
            "last_error", "last_error_details", "updated_at",
        ])
        return True
    except Exception:
        logger.exception("Failed to register existing local base image %s", row.image_ref)
        return False

def _base_image_wait_timeout_seconds(deployment_id: str | None) -> int:
    """Return only the deployment's dedicated base-image phase budget."""
    from core.settings_service import base_image_build_timeout_minutes

    if not deployment_id:
        return base_image_build_timeout_minutes() * 60
    remaining = deployment_phase_remaining_seconds(deployment_id)
    if remaining is None:
        return base_image_build_timeout_minutes() * 60
    return remaining


def _raise_base_image_failure(
    image_ref: str,
    current: dict[str, Any] | None,
    *,
    waiting_for_concurrent: bool = False,
) -> None:
    from deployments.common.exceptions import BaseImageBuildError

    current = current or {}
    raw_details = dict(current.get("last_error_details") or {})
    details = {
        **raw_details,
        "stage": "base_image",
        "base_image_ref": image_ref,
        "resource_policy_source": raw_details.get("resource_policy_source") or "server_owned",
        "retry_pending": bool(raw_details.get("retry_pending")),
        "docker_api_reached": raw_details.get("docker_api_reached"),
        "exception_type": raw_details.get("exception_type") or "RuntimeError",
        "waiting_for_concurrent": waiting_for_concurrent,
    }
    reason = (current.get("last_error") or "").strip()
    message = f"Base image build failed: {image_ref}. {reason or 'builder reported a failure without a reason'}"
    raise BaseImageBuildError(
        message,
        stage="base_image",
        technical_message=message,
        details=details,
    )


def ensure_base_images(
    config,
    *,
    build_policy=None,
    logger_sink=None,
    deployment_id: str | None = None,
    cancel_check=None,
    ownership_check=None,
) -> dict[str, str]:
    policy = base_image_settings()
    if not policy["enabled"]:
        return {}

    from django.db import IntegrityError
    from deployments.common.exceptions import BaseImageBuildError
    from deployments.common.resource_policy import resolve_build_policy

    effective_build_policy = resolve_build_policy(build_policy)
    try:
        release_stale_base_image_leases()
    except Exception:
        logger.exception("Failed to reconcile stale base image leases")
    specs = make_specs(config)
    if not specs:
        return {}

    host = _host_key()
    result: dict[str, str] = {}
    for spec in specs:
        _check_base_image_waiter(
            cancel_check=cancel_check,
            ownership_check=ownership_check,
        )
        key = f"{spec.logical_runtime}:{spec.version}:{spec.variant}"
        fingerprint = _spec_fingerprint(spec)
        with transaction.atomic():
            row = (
                BaseRuntimeImage.objects.select_for_update().filter(
                    logical_runtime=spec.logical_runtime,
                    runtime_version=spec.version,
                    variant=spec.variant,
                    architecture="",
                    docker_host=host,
                ).first()
            )
            if row is None:
                try:
                    with transaction.atomic():
                        row = BaseRuntimeImage.objects.create(
                            logical_runtime=spec.logical_runtime,
                            runtime_version=spec.version,
                            variant=spec.variant,
                            architecture="",
                            docker_host=host,
                            source_image=spec.source_image,
                            image_repository=spec.repository,
                            image_tag=spec.tag,
                            image_ref=spec.image_ref,
                            definition_fingerprint=fingerprint,
                            status=BaseRuntimeImage.Status.PENDING,
                            enabled=True,
                            auto_build=True,
                        )
                except IntegrityError:
                    # Another deployment won the unique identity race. The
                    # outer transaction remains usable because the create was
                    # isolated inside a savepoint.
                    row = BaseRuntimeImage.objects.select_for_update().get(
                        logical_runtime=spec.logical_runtime,
                        runtime_version=spec.version,
                        variant=spec.variant,
                        architecture="",
                        docker_host=host,
                    )
            if not row.enabled:
                raise RuntimeError(f"Base runtime image {key} is disabled by an administrator.")

            recorded_definition_matches = row.definition_fingerprint == fingerprint
            definition_changed = not recorded_definition_matches
            if row.status == BaseRuntimeImage.Status.BUILDING:
                if definition_changed:
                    pending = dict(row.last_error_details or {})
                    pending.update({
                        "rebuild_pending": True,
                        "pending_definition_fingerprint": fingerprint,
                        "pending_image_ref": spec.image_ref,
                        "pending_source_image": spec.source_image,
                        "pending_image_repository": spec.repository,
                        "pending_image_tag": spec.tag,
                    })
                    row.rebuild_requested = True
                    row.rebuild_requested_at = timezone.now()
                    row.last_error_details = pending
                    row.save(update_fields=[
                        "rebuild_requested", "rebuild_requested_at",
                        "last_error_details", "updated_at",
                    ])
            elif definition_changed or any(
                getattr(row, field) != value
                for field, value in {
                    "source_image": spec.source_image,
                    "image_repository": spec.repository,
                    "image_tag": spec.tag,
                    "image_ref": spec.image_ref,
                }.items()
            ):
                row.source_image = spec.source_image
                row.image_repository = spec.repository
                row.image_tag = spec.tag
                row.image_ref = spec.image_ref
                row.definition_fingerprint = fingerprint
                row.status = BaseRuntimeImage.Status.PENDING
                row.rebuild_requested = bool(definition_changed)
                row.rebuild_requested_at = timezone.now() if definition_changed else row.rebuild_requested_at
                if definition_changed:
                    # Keep image_id/image_digest as the last-known-good local
                    # artifact. They are intentionally not cleared here: a
                    # failed or in-progress renewal must not make an already
                    # usable base image unavailable to application deploys.
                    row.last_error = ""
                    row.last_error_details = {}
                row.save(update_fields=[
                    "source_image", "image_repository", "image_tag", "image_ref",
                    "definition_fingerprint", "status", "rebuild_requested",
                    "rebuild_requested_at", "image_id", "image_digest",
                    "last_error", "last_error_details", "updated_at",
                ])

            local_image = _get_local_base_image(row.image_ref)
            local_exists = local_image is not None
            local_image_id = str(getattr(local_image, "id", "") or "")
            local_labels = (
                ((getattr(local_image, "attrs", {}) or {}).get("Config") or {}).get("Labels") or {}
                if local_exists else {}
            )
            local_fingerprint = str(local_labels.get("io.passdeployer.base-definition") or "")
            local_compatible = bool(local_exists and local_fingerprint == fingerprint)
            recorded_image_matches = bool(
                recorded_definition_matches
                and row.image_id
                and local_image_id
                and str(row.image_id) == local_image_id
            )
            logger.info(
                "Base-image cache inspection ref=%s host=%s status=%s auto_register=%s "
                "auto_build=%s local_exists=%s row_fingerprint_match=%s label_fingerprint_match=%s "
                "recorded_image_id_match=%s expected_fingerprint=%s local_fingerprint=%s",
                row.image_ref,
                host,
                row.status,
                bool(policy["auto_register_existing"]),
                bool(row.auto_build and policy["auto_build"]),
                local_exists,
                recorded_definition_matches,
                local_compatible,
                recorded_image_matches,
                fingerprint,
                local_fingerprint or "missing",
            )

            if (
                policy["auto_register_existing"]
                and _can_use_compatible_local_base_image(
                    row,
                    fingerprint,
                    local_exists=local_exists,
                    local_compatible=local_compatible,
                    local_image_id=local_image_id,
                    recorded_image_definition_matches=recorded_definition_matches,
                )
            ):
                # An exact image ID recorded under the same definition fingerprint
                # remains trusted even if an older image lacks the fingerprint label.
                if row.status != BaseRuntimeImage.Status.BUILDING:
                    marked = _mark_local_image_ready(row, expected_fingerprint=fingerprint)
                    if not marked and recorded_image_matches:
                        row.status = BaseRuntimeImage.Status.READY
                        row.save(update_fields=["status", "updated_at"])
                logger.info(
                    "Using compatible local base image ref=%s cache=compatible-local recorded_image_id_match=%s",
                    row.image_ref,
                    recorded_image_matches,
                )
                result[logical_key(spec)] = row.image_ref
                if deployment_id:
                    acquire_base_image_leases([row.image_ref], deployment_id)
                if logger_sink:
                    logger_sink.info(
                        "base_image",
                        f"Using compatible local base image {row.image_ref}.",
                        progress=18,
                        details={
                            "image": row.image_ref,
                            "runtime": key,
                            "cache": "compatible-local",
                            "definition_fingerprint": fingerprint,
                            "registry_status": row.status,
                            "rebuild_requested": bool(row.rebuild_requested),
                            "background_build_task_id": str(row.build_task_id or ""),
                        },
                    )
                continue

            if (
                policy["auto_register_existing"]
                and row.status in {
                    BaseRuntimeImage.Status.BUILDING,
                    BaseRuntimeImage.Status.FAILED,
                    BaseRuntimeImage.Status.PENDING,
                }
                and _can_use_last_known_good_local_base_image(
                    row,
                    local_image=local_image,
                    expected_runtime=f"{row.logical_runtime}:{row.runtime_version}:{row.variant}",
                )
            ):
                result[logical_key(spec)] = row.image_ref
                if deployment_id:
                    acquire_base_image_leases([row.image_ref], deployment_id)
                if logger_sink:
                    logger_sink.info("base_image",
                        f"Using existing local base image {row.image_ref} while registry state is {row.status}.",
                        progress=18,
                        details={
                            "image": row.image_ref,
                            "runtime": key,
                            "cache": "last-known-good",
                            "definition_fingerprint": fingerprint,
                            "registry_status": row.status,
                            "rebuild_requested": bool(row.rebuild_requested),
                            "background_build_task_id": str(row.build_task_id or ""),
                            "last_known_good_image_id": row.image_id,
                            "local_verification": (
                                "image_id" if row.image_id else "runtime_label_or_exact_ref_fallback"
                            ),
                        },
                    )
                continue

            if logger_sink:
                logger_sink.info(
                    "base_image",
                    f"Base image resolution: runtime={key}, image={row.image_ref}, status={row.status}, docker_local={local_exists}, rebuild_requested={row.rebuild_requested}.",                    progress=17,
                    details={
                        "image": row.image_ref, "runtime": key, "status": row.status,
                        "docker_local": local_exists, "rebuild_requested": bool(row.rebuild_requested),
                        "definition_fingerprint": fingerprint,
                    },
                )
            if row.status == BaseRuntimeImage.Status.READY and local_compatible and not row.rebuild_requested and row.definition_fingerprint == fingerprint:
                result[logical_key(spec)] = row.image_ref
                if deployment_id:
                    acquire_base_image_leases([row.image_ref], deployment_id)
                if logger_sink:
                    logger_sink.info(
                        "base_image",
                        f"Using cached base image {row.image_ref}.",
                        progress=17,
                        details={"image": row.image_ref, "runtime": key, "cache": "hit", "definition_fingerprint": fingerprint},
                    )
                continue

            if not local_exists:
                cache_miss_reason = "image-not-present-on-build-daemon"
            elif not policy["auto_register_existing"]:
                cache_miss_reason = "auto-register-existing-disabled"
            elif not recorded_definition_matches:
                cache_miss_reason = "database-definition-fingerprint-mismatch"
            elif not local_compatible and not recorded_image_matches:
                cache_miss_reason = "local-image-fingerprint-unverified"
            else:
                cache_miss_reason = "registry-state-or-rebuild-request"
            logger.warning(
                "Base-image cache miss ref=%s reason=%s status=%s rebuild_requested=%s "
                "auto_register=%s local_image_id=%s row_image_id=%s",
                row.image_ref,
                cache_miss_reason,
                row.status,
                bool(row.rebuild_requested),
                bool(policy["auto_register_existing"]),
                local_image_id or "missing",
                str(row.image_id or "missing"),
            )

            if deployment_id:
                mark_base_image_phase_started(deployment_id)

            effective_auto_build = bool(row.auto_build and policy["auto_build"])
            if not effective_auto_build and not local_exists:
                raise RuntimeError(
                    f"Base runtime image {key} is not cached locally and auto-build is disabled. "
                    "Enable Auto Build or rebuild it from the admin panel."
                )

            if row.status == BaseRuntimeImage.Status.BUILDING:
                age_seconds = 0
                if row.build_started_at:
                    age_seconds = max(0, (timezone.now() - row.build_started_at).total_seconds())
                if age_seconds > _base_image_wait_timeout_seconds(None) and not local_exists:
                    previous_task_id = str(row.build_task_id or "")
                    recovery_owner = f"base-recovery-{uuid.uuid4()}"
                    owner = True
                    row.status = BaseRuntimeImage.Status.BUILDING
                    row.build_started_at = timezone.now()
                    row.build_task_id = recovery_owner
                    row.build_owner_deployment_id = ""
                    row.last_error = "Recovered stale base-image build."
                    row.last_error_details = {
                        "stage": "base_image", "retry_pending": False,
                        "recovered_stale": True, "superseded_task_id": previous_task_id,
                    }
                    row.save(update_fields=[
                        "status", "build_started_at", "build_task_id",
                        "build_owner_deployment_id", "last_error",
                        "last_error_details", "updated_at",
                    ])
                else:
                    row_id = row.pk
                    image_ref = row.image_ref
                    owner = False
            else:
                owner = True
                row.status = BaseRuntimeImage.Status.BUILDING
                row.build_started_at = timezone.now()
                row.build_completed_at = None
                row.last_error = ""
                row.last_error_details = dict(row.last_error_details or {})
                row.save(update_fields=["status", "build_started_at", "build_completed_at", "last_error", "last_error_details", "updated_at"])

        if not owner:
            logger.info(
                "Deployment waiting for existing base-image task image=%s task_id=%s started_at=%s deployment=%s",
                image_ref,
                str(row.build_task_id or ""),
                row.build_started_at.isoformat() if row.build_started_at else "",
                str(deployment_id or ""),
            )
            if logger_sink:
                logger_sink.info(
                    "base_image",
                    f"Base runtime image {image_ref} is currently being built by another worker. Waiting for the shared build to complete.",
                    progress=17,
                    details={
                        "image": image_ref, "runtime": key, "cache": "waiting",
                        "waiting_for_existing_build": True,
                        "owner_task_id": str(row.build_task_id or ""),
                        "build_started_at": row.build_started_at.isoformat() if row.build_started_at else None,
                    },
                )
            timeout = _base_image_wait_timeout_seconds(deployment_id)
            if _wait_for_existing_build(
                row_id,
                image_ref,
                timeout=timeout,
                cancel_check=cancel_check,
                ownership_check=ownership_check,
            ):
                current = BaseRuntimeImage.objects.filter(pk=row_id).values(
                    "status", "definition_fingerprint", "rebuild_requested"
                ).first()
                if (
                    current
                    and current["status"] == BaseRuntimeImage.Status.READY
                    and current["definition_fingerprint"] == fingerprint
                    and not current["rebuild_requested"]
                ):
                    result[logical_key(spec)] = image_ref
                    if deployment_id:
                        acquire_base_image_leases([image_ref], deployment_id)
                    if logger_sink:
                        logger_sink.info(
                            "base_image",
                            f"Waited for concurrent base image build {image_ref}; cache hit.",
                            progress=18, details={"image": image_ref, "runtime": key, "cache": "waited"},
                        )
                    continue
                continue
            current = BaseRuntimeImage.objects.filter(pk=row_id).values(
                "status", "image_ref", "last_error", "last_error_details",
                "build_task_id", "build_started_at",
            ).first()
            if current and current["status"] == BaseRuntimeImage.Status.FAILED:
                _raise_base_image_failure(image_ref, current, waiting_for_concurrent=True)
            logger.error(
                "Timed out waiting for shared base-image task image=%s task_id=%s status=%s celery_state=%s timeout_seconds=%s error=%s",
                image_ref,
                str((current or {}).get("build_task_id") or ""),
                (current or {}).get("status"),
                (current or {}).get("last_error_details", {}).get("celery_state", "unknown"),
                timeout,
                (current or {}).get("last_error") or "",
            )
            raise BaseImageBuildError(
                f"The required base runtime image {image_ref} could not become ready within the base-image build/wait limit.",
                stage="base_image",
                details={
                    "stage": "base_image", "base_image_ref": image_ref,
                    "resource_policy_source": "server_owned",
                    "timeout_phase": "base_image",
                    "timeout_minutes": round(timeout / 60, 2),
                    "retry_pending": bool((current or {}).get("last_error_details", {}).get("retry_pending")),
                    "builder_state": (current or {}).get("status"),
                    "builder_task_id": str((current or {}).get("build_task_id") or ""),
                    "builder_started_at": (
                        row.build_started_at.isoformat() if row.build_started_at else None
                    ),
                    "dispatch_diagnostics": dict((current or {}).get("last_error_details") or {}),
                    "docker_api_reached": (current or {}).get("last_error_details", {}).get("docker_api_reached"),
                },
            )

        task_dispatched = False
        task_id = ""
        if logger_sink:
            logger_sink.info(
                "base_image",
                f"Queueing dedicated base-image build {spec.image_ref}.",
                progress=17,
                details={
                    "image": spec.image_ref, "runtime": key, "cache": "miss",
                    "source_image": spec.source_image, "resource_policy_source": "server_owned",
                    "resource_policy_complete": True,
                },
            )
        try:
            if deployment_id:
                acquire_base_image_leases([spec.image_ref], deployment_id)
            task_id = f"base-image-{row.pk}-{uuid.uuid4()}"
            BaseRuntimeImage.objects.filter(pk=row.pk, status=BaseRuntimeImage.Status.BUILDING).update(
                build_task_id=task_id,
                build_owner_deployment_id=str(deployment_id or "")[:255],
                updated_at=timezone.now(),
            )
            from deployments.celery.tasks import build_base_runtime_image
            logger.info(
                "Publishing deployment-required base-image task task_id=%s image=%s queue=%s deployment=%s",
                task_id,
                spec.image_ref,
                BASE_IMAGE_TASK_QUEUE,
                str(deployment_id or ""),
            )
            published = build_base_runtime_image.apply_async(
                args=[str(row.pk)],
                kwargs={"build_policy": effective_build_policy},
                task_id=task_id,
                queue=BASE_IMAGE_TASK_QUEUE,
                routing_key=BASE_IMAGE_TASK_QUEUE,
            )
            task_dispatched = True
            logger.info(
                "Published deployment-required base-image task requested_id=%s broker_task_id=%s image=%s queue=%s",
                task_id,
                getattr(published, "id", None),
                spec.image_ref,
                BASE_IMAGE_TASK_QUEUE,
            )
            timeout = _base_image_wait_timeout_seconds(deployment_id)
            if not _wait_for_existing_build(
                row.pk,
                spec.image_ref,
                timeout=timeout,
                cancel_check=cancel_check,
                ownership_check=ownership_check,
            ):
                current = BaseRuntimeImage.objects.filter(pk=row.pk).values(
                    "status", "image_ref", "last_error", "last_error_details"
                ).first()
                if current and current["status"] == BaseRuntimeImage.Status.FAILED:
                    _raise_base_image_failure(spec.image_ref, current)
                logger.error(
                    "Timed out waiting for dispatched base-image task image=%s task_id=%s status=%s timeout_seconds=%s error=%s",
                    spec.image_ref,
                    task_id,
                    (current or {}).get("status"),
                    timeout,
                    (current or {}).get("last_error") or "",
                )
                raise BaseImageBuildError(
                    f"The required base runtime image {spec.image_ref} could not become ready within the base-image build/wait limit.",
                    stage="base_image",
                    details={
                        "stage": "base_image", "base_image_ref": spec.image_ref,
                        "resource_policy_source": "server_owned",
                        "timeout_phase": "base_image",
                        "timeout_minutes": round(timeout / 60, 2),
                        "builder_task_id": task_id,
                        "builder_started_at": row.build_started_at.isoformat() if row.build_started_at else None,
                        "dispatch_diagnostics": dict((current or {}).get("last_error_details") or {}),
                        "retry_pending": bool((current or {}).get("last_error_details", {}).get("retry_pending")),
                    },
                )
            result[logical_key(spec)] = spec.image_ref
        except BaseImageBuildError:
            raise
        except Exception as exc:
            if task_dispatched:
                raise
            logger.exception(
                "Base-image setup/dispatch failed before a task was accepted image=%s task_id=%s",
                spec.image_ref,
                task_id,
            )
            details = {
                "stage": "base_image_dispatch", "base_image_ref": spec.image_ref,
                "resource_policy_source": "server_owned", "retry_pending": False,
                "docker_api_reached": False, "exception_type": type(exc).__name__,
                "technical_message": str(exc) or type(exc).__name__,
            }
            dispatch_filter = {
                "pk": row.pk,
                "status": BaseRuntimeImage.Status.BUILDING,
            }
            if task_id:
                dispatch_filter["build_task_id"] = task_id
            BaseRuntimeImage.objects.filter(**dispatch_filter).update(
                status=BaseRuntimeImage.Status.PENDING, build_task_id="", build_owner_deployment_id="",
                last_error=str(exc), last_error_details=details,
                build_completed_at=timezone.now(), updated_at=timezone.now(),
            )
            raise
    return result

from deployments.build.base_image_leases import (
    acquire_base_image_leases,
    release_base_image_leases,
    release_stale_base_image_leases,
)
