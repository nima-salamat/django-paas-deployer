"""Lifecycle transaction for deleting a Service and its owned resources."""

from __future__ import annotations

from django.db import transaction

from core.global_settings.config import SERVICE_STATUS_CHOICES
from deployments.core.state.locks import acquire_service_deployment_transaction_lock
from services.lifecycle import bump_lifecycle
from services.models import Service


class ServiceDeletionConflict(RuntimeError):
    """A Service changed to a state in which deletion must not proceed."""

    code = "service_deletion_conflict"


class ServiceDeletionCoordinator:
    """Fence lifecycle work, clean owned resources, then remove the DB row."""

    def __init__(self, *, cleanup_resources, delete_row) -> None:
        self.cleanup_resources = cleanup_resources
        self.delete_row = delete_row

    def delete(self, service_id) -> None:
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

                # Release rows protect ServiceRevision rows. Remove them before
                # Django's deletion collector starts the Service cascade.
                self.cleanup_resources(service)
                self.delete_row(service)
