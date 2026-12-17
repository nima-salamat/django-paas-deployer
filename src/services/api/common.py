import functools
import logging
import os
import tarfile
import tempfile
from django.db import transaction
from django.http import FileResponse
from ..models import Service, PrivateNetwork, Volume
from deploy.models import Deploy
from django.shortcuts import get_object_or_404
from ..serializers import (
    PrivateNetworkSerializer,
    ServiceSerializer,
    VolumeSerializer,
    GetServiceSerializer,
)
from rest_framework.viewsets import ModelViewSet
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated, BasePermission
from auth_users.authentication import SessionJWTAuthentication as JWTAuthentication
from rest_framework.pagination import PageNumberPagination
from rest_framework.decorators import api_view, authentication_classes, permission_classes, action
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
from deployments.celery.tasks import deploy as start_service
from deployments.celery.tasks import stop as stop_service
from deployments.celery.tasks import run_db_deploy  # DB platforms
from core.global_settings.config import SERVICE_STATUS_CHOICES
from core.utils import make_uuid4
from deployments.core.db_deployer import DB_PLATFORMS, DBDeployer
from deployments.core.deploy import Deploy as OrchestratorDeploy
from deployments.core.manager.container_manager import Container
from deployments.core.manager.client_manager import Client
from docker.errors import NotFound as DockerNotFound
from deployments.core.swarm import SwarmRuntime, swarm_enabled
from deployments.core.state.manager import StateManager


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Permission helpers (aligned with users.admin_apis Rule system)
# ---------------------------------------------------------------------------
def _user_rules(user) -> list:
    try:
        return list(user.rule.rules or [])
    except Exception:
        return []


def _user_has_rule(user, code: str) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    return code in _user_rules(user)


def _can_view_all_services(user) -> bool:
    """Admin panel: list/inspect any user's services."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    if not user.is_staff:
        return False
    return _user_has_rule(user, "services.view") or _user_has_rule(user, "services.manage")


def _can_manage_all_services(user) -> bool:
    """Admin panel: mutate any user's services / volumes / networks."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    if not user.is_staff:
        return False
    return (
        _user_has_rule(user, "services.manage")
        or _user_has_rule(user, "services.delete")
        or _user_has_rule(user, "volumes.manage")
        or _user_has_rule(user, "networks.manage")
    )


def _can_delete_services(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    if not user.is_staff:
        return False
    return _user_has_rule(user, "services.delete") or _user_has_rule(user, "services.manage")


def _service_is_mutable(service) -> tuple:
    """
    Volume attach / detach / mounted-delete is allowed when:
      1. service status is idle (stopped / failed / succeeded / empty — NOT
         running, deploying, queued, stopping, pending)
      2. Docker *container* for this service does not exist (even if exited)

    Image presence alone does NOT block: after a normal stop the image may
    remain, and volume topology changes are still safe without a container.
    Use purge_service_runtime if you also want images removed.

    Returns (ok: bool, reason: str).
    """
    if service is None:
        return True, ""

    status = str(getattr(service, "status", "") or "").lower().strip()
    busy = {
        "queued",
        "deploying",
        "stopping",
        "running",
        "updating...",
        "pending",
    }
    if status in busy:
        return (
            False,
            f"Service is '{status}'. Stop it first, then change volumes.",
        )

    name = service.get_docker_service_name()
    try:
        client = Client()()
        try:
            c = client.containers.get(name)
            state = ""
            try:
                state = (c.attrs or {}).get("State", {}).get("Status", "") or c.status
            except Exception:
                state = getattr(c, "status", "") or ""
            return (
                False,
                f"Container still exists (status={state or 'unknown'}). "
                "Use Danger zone → Remove runtime first, then change volumes.",
            )
        except DockerNotFound:
            pass
        except Exception as exc:
            # Unreachable docker: do NOT block — service is already stopped in DB.
            # Blocking here made detach impossible even with no container.
            logger.warning("container check for %s (non-blocking): %s", name, exc)
    except Exception as exc:
        logger.warning("docker client for mutability check (non-blocking): %s", exc)

    return True, ""



def _docker_volume_exists(volume) -> bool:
    """True if the underlying Docker volume is present.

    Import the resolver lazily to avoid coupling common.py to volume_files.py
    (volume_files.py itself imports common helpers).
    """
    try:
        from .volume_files import _get_docker_volume
        _get_docker_volume(volume)
        return True
    except DockerNotFound:
        return False
    except Exception as exc:
        logger.warning(
            "docker volume exists check failed for %s: %s",
            getattr(volume, "name", "?"),
            exc,
        )
        return False


def _get_service_for_user(request, service_id, *, for_update=False, require_manage=False):
    """
    Resolve a service by id for the *current user only*.

    Used exclusively by user-facing endpoints (start/stop/purge/...).
    Even superusers and staff with admin rules only operate on *their own*
    services here. Cross-user access lives under /admin/services/.
    require_manage is kept for call-site compatibility but ownership is
    always enforced.
    """
    qs = Service.objects.all()
    if for_update:
        qs = qs.select_for_update()
    return qs.get(id=service_id, user=request.user)


def _get_service_for_user_or_share(
    request,
    service_id,
    *,
    action: str = "can_view",
    for_update: bool = False,
):
    """
    Resolve a service the user owns OR has been granted via ServiceShare.

    Returns (service, share_or_None).
    Raises Service.DoesNotExist or PermissionError.
    """
    qs = Service.objects.all()
    if for_update:
        qs = qs.select_for_update()

    try:
        service = qs.get(id=service_id, user=request.user)
        return service, None
    except Service.DoesNotExist:
        pass

    try:
        service = qs.get(id=service_id)
    except Service.DoesNotExist:
        raise

    from .sharing import user_can_access_service

    allowed, share = user_can_access_service(service, request.user, action=action)
    if not allowed:
        raise PermissionError(
            f"You do not have permission to perform '{action}' on this service."
        )
    return service, share


def _purge_service_runtime(service) -> dict:
    """Fence the service as stopped, then purge its runtime under the lifecycle lock.

    The desired-state fence must commit before runtime/image cleanup. Otherwise
    the periodic reconciler can observe the intentionally removed Swarm service
    as unhealthy and try to recreate it from an image that purge has just deleted.
    """
    from deployments.common.exceptions import DeploymentLockError
    from deployments.core.state.locks import acquire_service_deployment_lock
    from services.lifecycle import bump_lifecycle

    service_id = str(service.pk)
    with acquire_service_deployment_lock(service_id, timeout_seconds=10.0):
        # The object may have been loaded before waiting for the lock. Re-read it
        # so the busy-state check and lifecycle generation are based on current DB state.
        service = type(service).objects.select_related("plan").get(pk=service.pk)
        status_now = str(getattr(service, "status", "") or "").lower()
        if status_now in {"queued", "deploying", "stopping"}:
            raise DeploymentLockError(
                f"Service is busy ({status_now}); runtime purge was not started.",
                details={
                    "service_id": service_id,
                    "status": status_now,
                    "operation": "purge_runtime",
                },
            )

        generation = bump_lifecycle(service.pk, desired_state="stopped")
        StateManager.transition_service(
            service.pk,
            SERVICE_STATUS_CHOICES.STOPPING,
            update_fields={
                "desired_state": "stopped",
                "task_id": None,
                "deploy_started": None,
            },
            expected_lifecycle_generation=generation,
            expected_desired_state="stopped",
        )

        try:
            report = _purge_service_runtime_resources(service)
        except Exception as exc:
            logger.exception(
                "Unexpected runtime purge failure for service=%s.",
                service_id,
            )
            report = {
                "runtime": "docker-swarm" if swarm_enabled() else "docker",
                "services": [],
                "container": None,
                "images": [],
                "errors": [f"runtime purge: {exc}"],
                "runtime_converged": False,
            }

        final_status = (
            SERVICE_STATUS_CHOICES.STOPPED
            if report.get("runtime_converged")
            else SERVICE_STATUS_CHOICES.FAILED
        )
        try:
            StateManager.transition_service(
                service.pk,
                final_status,
                update_fields={
                    "desired_state": "stopped",
                    "task_id": None,
                    "deploy_started": None,
                },
                expected_lifecycle_generation=generation,
                expected_desired_state="stopped",
            )
        except Exception as exc:
            logger.exception(
                "Could not persist final runtime purge state for service=%s.",
                service_id,
            )
            report.setdefault("errors", []).append(
                f"state transition: {exc}"
            )

        report["lifecycle_generation"] = generation
        report["service_status"] = (
            "stopped" if final_status == SERVICE_STATUS_CHOICES.STOPPED else "failed"
        )
        return report


def _purge_service_runtime_resources(service) -> dict:
    """Stop/remove the runtime, then release only application images owned by this service."""
    name = service.get_docker_service_name()
    service_id = str(service.pk)
    using_swarm = swarm_enabled()
    report = {
        "runtime": "docker-swarm" if using_swarm else "docker",
        "services": [],
        "container": None,
        "images": [],
        "errors": [],
        "runtime_converged": False,
    }

    if using_swarm:
        try:
            runtime = SwarmRuntime()
            names = runtime.service_names_for_service(service_id)
            # Swarm deletion is asynchronous. This helper waits for tasks to
            # drain and removes their stopped containers before image cleanup.
            runtime.remove_service_group(service_id)
            remaining_names = runtime.service_names_for_service(service_id)
            if remaining_names:
                raise RuntimeError(
                    "Swarm still reports service resources after removal: "
                    + ", ".join(sorted(remaining_names))
                )
            if names:
                report["services"] = [
                    {"name": service_name, "result": "removed"}
                    for service_name in names
                ]
            else:
                report["services"] = [{"name": name, "result": "absent"}]
            report["runtime_converged"] = True
        except Exception as exc:
            report["errors"].append(f"swarm runtime: {exc}")
    else:
        try:
            client = Client()()
        except Exception as exc:
            report["errors"].append(f"docker client: {exc}")
            return report

        is_database_service = str(
            getattr(getattr(service, "plan", None), "platform", "") or ""
        ).strip().lower() in DB_PLATFORMS

        if is_database_service:
            try:
                # Database runtimes have an owner-checked removal contract.
                # Do not fall back to Docker's raw name-based removal when
                # DBDeployer refuses an unknown or mismatched service owner.
                DBDeployer().remove(name, service_id=service_id)
                try:
                    client.containers.get(name)
                except DockerNotFound:
                    report["container"] = "removed"
                    report["runtime_converged"] = True
                else:
                    raise RuntimeError(
                        f"Database container {name!r} still exists after DBDeployer removal."
                    )
            except DockerNotFound:
                report["container"] = "absent"
                report["runtime_converged"] = True
            except Exception as exc:
                report["container"] = "failed"
                report["errors"].append(f"remove database container: {exc}")
        else:
            try:
                container = client.containers.get(name)
                try:
                    container.reload()
                    if str(getattr(container, "status", "") or "").lower() == "running":
                        try:
                            container.stop(timeout=15)
                        except Exception as stop_exc:
                            # Force removal below is the authoritative operation.
                            logger.warning(
                                "Graceful stop failed for container %s; attempting force removal: %s",
                                name,
                                stop_exc,
                            )
                except Exception as inspect_exc:
                    logger.warning(
                        "Container inspection failed for %s; attempting force removal: %s",
                        name,
                        inspect_exc,
                    )
                try:
                    container.remove(force=True)
                    # Verify against the daemon rather than trusting an accepted
                    # remove request; image cleanup must not race a live container.
                    try:
                        client.containers.get(name)
                    except DockerNotFound:
                        report["container"] = "removed"
                        report["runtime_converged"] = True
                    else:
                        raise RuntimeError(
                            f"Container {name!r} still exists after force removal."
                        )
                except DockerNotFound:
                    report["container"] = "absent"
                    report["runtime_converged"] = True
                except Exception as exc:
                    report["container"] = "failed"
                    report["errors"].append(f"remove container: {exc}")
            except DockerNotFound:
                report["container"] = "absent"
                report["runtime_converged"] = True
            except Exception as exc:
                report["container"] = "error"
                report["errors"].append(f"container: {exc}")

    # Image refs are removed only after the service runtime has converged.
    # Image refs are removed only after the service runtime has converged.
    # The previous implementation tried just <service>:latest and used
    # force=True, while native Swarm images are tagged with immutable
    # version/release suffixes (for example app-...:1.00-r<release>). Reuse
    # the ownership-aware cleanup used by Service deletion to discover those
    # tags, preserve shared/base images, and protect images referenced elsewhere.
    if report["runtime_converged"]:
        try:
            from services.signals import _cleanup_service_cache_images

            cleanup_result = _cleanup_service_cache_images(
                service,
                image_repository=name,
            ) or {}
            report["images"].append({
                "service_id": service_id,
                "result": "owned_application_images_released",
                "cleanup": cleanup_result,
            })
            retained = int(cleanup_result.get("retained") or 0)
            if retained:
                report["images"].append({
                    "service_id": service_id,
                    "result": "retained",
                    "count": retained,
                    "image_ids": list(cleanup_result.get("retained_image_ids") or []),
                    "detail": "Some images are still referenced by another deployment, base runtime, Swarm service, or container.",
                })
        except Exception as exc:
            report["images"].append({
                "service_id": service_id,
                "result": "error",
                "detail": str(exc)[:500],
            })
            report["errors"].append(f"application image cleanup: {exc}")


    return report



def _parse_deploy_config(raw) -> dict:
    """Normalize Deploy.config whether stored as dict or JSON string."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        import json

        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, str) and parsed.strip():
                parsed2 = json.loads(parsed)
                if isinstance(parsed2, dict):
                    return parsed2
        except Exception:
            pass
    return {}


def _resolve_platform(deploy) -> str:
    """config.platform → service.plan.platform → docker."""
    cfg = _parse_deploy_config(getattr(deploy, "config", None))
    p = str(cfg.get("platform") or "").strip().lower()
    if p:
        return p
    service = getattr(deploy, "service", None)
    plan = getattr(service, "plan", None) if service is not None else None
    if plan is not None and getattr(plan, "platform", None):
        return str(plan.platform).strip().lower()
    if service is not None and getattr(service, "plan_id", None):
        try:
            from plans.models import Plan

            plat = (
                Plan.objects.filter(pk=service.plan_id)
                .values_list("platform", flat=True)
                .first()
            )
            if plat:
                return str(plat).strip().lower()
        except Exception:
            logger.exception("Failed to resolve plan.platform")
    return "docker"


class ServiceAdminPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


