"""Worker handler and owner-fenced state updates for base-image builds."""

from __future__ import annotations

import logging

from django.utils import timezone

from deploy.models import BaseRuntimeImage

logger = logging.getLogger(__name__)

def _mark_base_image_retry_pending(base_image_id, task_id: str, exc: Exception) -> None:
    row = BaseRuntimeImage.objects.filter(pk=base_image_id).values(
        "build_task_id", "last_error_details", "image_ref"
    ).first()
    if not row or str(row.get("build_task_id") or "") != str(task_id):
        logger.info(
            "Ignoring retry-pending state from superseded base-image task id=%s base=%s",
            task_id, base_image_id,
        )
        return
    details = dict(row.get("last_error_details") or {})
    details.update({
        "stage": "base_image",
        "exception_type": type(exc).__name__,
        "technical_message": str(exc) or type(exc).__name__,
        "retry_pending": True,
        "base_image_ref": row.get("image_ref") or "",
        "resource_policy_source": "server_owned",
    })
    BaseRuntimeImage.objects.filter(
        pk=base_image_id,
        status=BaseRuntimeImage.Status.BUILDING,
        build_task_id=str(task_id),
    ).update(
        build_completed_at=None,
        last_error=str(exc),
        last_error_details=details,
        updated_at=timezone.now(),
    )

def _mark_base_image_terminal_failure(base_image_id, task_id: str, exc: Exception) -> None:
    current = (
        BaseRuntimeImage.objects.filter(pk=base_image_id)
        .values("image_ref", "last_error_details")
        .first()
        or {}
    )
    details = dict(current.get("last_error_details") or {})
    details.update({
        "stage": "base_image",
        "exception_type": type(exc).__name__,
        "technical_message": str(exc) or type(exc).__name__,
        "retry_pending": False,
        "base_image_ref": current.get("image_ref") or "",
        "resource_policy_source": "server_owned",
    })
    updated = BaseRuntimeImage.objects.filter(
        pk=base_image_id,
        status=BaseRuntimeImage.Status.BUILDING,
        build_task_id=str(task_id),
    ).update(
        status=BaseRuntimeImage.Status.FAILED,
        build_task_id="",
        build_owner_deployment_id="",
        last_error=str(exc),
        last_error_details=details,
        build_completed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if not updated:
        logger.info(
            "Ignoring terminal base-image failure from superseded task id=%s base=%s",
            task_id,
            base_image_id,
        )



def handle_build_base_runtime_image(
    task, base_image_id, force_rebuild=False, build_policy=None, *,
    mark_retry_pending, mark_terminal_failure, logger,
) -> None:
    """Build/rebuild one registered operator base runtime image.

    Resource limits use the same server-owned policy contract as application
    image builds. force_rebuild is a build option, never a resource-policy field.
    """
    from deploy.base_images import build_registered_base_image
    from deploy.models import BaseRuntimeImage
    from deployments.common.exceptions import StaleDeploymentWorkerError
    from deployments.common.resource_policy import resolve_build_policy

    delivery = dict(getattr(task.request, "delivery_info", {}) or {})
    row_info = (
        BaseRuntimeImage.objects.filter(pk=base_image_id)
        .values("image_ref", "status", "build_task_id", "build_started_at")
        .first()
        or {}
    )
    logger.info(
        "Base-image worker accepted task task_id=%s base_image_id=%s image=%s status=%s registry_owner=%s queue=%s routing_key=%s retries=%s hostname=%s",
        task.request.id,
        base_image_id,
        row_info.get("image_ref") or "",
        row_info.get("status") or "missing",
        row_info.get("build_task_id") or "",
        delivery.get("exchange") or "",
        delivery.get("routing_key") or "",
        task.request.retries,
        task.request.hostname or "",
    )

    try:
        effective_policy = resolve_build_policy(build_policy)
    except (TypeError, ValueError) as exc:
        mark_terminal_failure(base_image_id, str(task.request.id), exc)
        logger.exception(
            "Base image resource-policy construction failed id=%s: %s",
            base_image_id,
            exc,
        )
        raise

    try:
        logger.info(
            "Base-image worker starting registered build task_id=%s base_image_id=%s image=%s",
            task.request.id,
            base_image_id,
            row_info.get("image_ref") or "",
        )
        build_registered_base_image(
            base_image_id,
            task_id=str(task.request.id),
            force_rebuild=bool(force_rebuild),
            build_policy=effective_policy,
        )
        logger.info(
            "Base-image worker completed task task_id=%s base_image_id=%s image=%s",
            task.request.id,
            base_image_id,
            row_info.get("image_ref") or "",
        )
    except StaleDeploymentWorkerError as exc:
        # A monitor/replacement worker has already fenced this task. Retrying
        # the old Celery message would only resurrect a superseded owner.
        logger.info(
            "Base-image task lost build ownership; stopping task id=%s base=%s: %s",
            task.request.id,
            base_image_id,
            exc,
        )
        return
    except Exception as exc:
        if isinstance(exc, TimeoutError):
            mark_terminal_failure(base_image_id, str(task.request.id), exc)
            logger.exception(
                "Base image build reached its dedicated lifecycle deadline id=%s: %s",
                base_image_id,
                exc,
            )
            raise
        if task.request.retries < task.max_retries:
            mark_retry_pending(base_image_id, str(task.request.id), exc)
            logger.warning(
                "Base image build failed; retrying id=%s attempt=%d/%d: %s",
                base_image_id,
                task.request.retries + 1,
                task.max_retries + 1,
                exc,
            )
            raise task.retry(exc=exc)

        mark_terminal_failure(base_image_id, str(task.request.id), exc)
        logger.exception(
            "Base image build exhausted retries id=%s: %s",
            base_image_id,
            exc,
        )
        raise

