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
from deployments.common.docker_identity import canonical_image_ref
from deployments.core.manager.client_manager import Client
from deployments.core.swarm import SwarmRuntime, swarm_enabled
from deployments.common.exceptions import DeploymentLockError
from docker.errors import NotFound as DockerNotFound


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Permission helpers (aligned with users.admin_apis Rule system)
# ---------------------------------------------------------------------------

from services.revisioning import get_active_deploy

from .common import (  # explicit: import * skips names starting with _
    ServiceAdminPagination,
    _can_view_all_services,
    _can_manage_all_services,
    _can_delete_services,
    _purge_service_runtime,
    _service_is_mutable,
    _resolve_platform,
    _parse_deploy_config,
)

class HasServicesViewRule(BasePermission):
    """Superuser OR staff with services.view / services.manage."""

    def has_permission(self, request, view):
        return _can_view_all_services(request.user)


class HasServicesManageRule(BasePermission):
    """Superuser OR staff with services.manage / services.delete."""

    def has_permission(self, request, view):
        return _can_manage_all_services(request.user)


class AdminServiceViewSet(ModelViewSet):
    """
    /admin/services/ — list/inspect all services (or filter by user_id).

    GET requires services.view (or manage).
    Write operations require services.manage.
    """

    queryset = Service.objects.all().select_related("user", "network", "plan")
    serializer_class = ServiceSerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, HasServicesViewRule]
    pagination_class = ServiceAdminPagination
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("update", "partial_update", "destroy", "create"):
            return [IsAuthenticated(), HasServicesManageRule()]
        return [IsAuthenticated(), HasServicesViewRule()]

    def get_queryset(self):
        qs = super().get_queryset()
        user_id = (
            self.request.query_params.get("user_id")
            or self.request.query_params.get("user")
        )
        if user_id:
            qs = qs.filter(user_id=user_id)
        q = self.request.query_params.get("q_search") or self.request.query_params.get("q")
        if q:
            from django.db.models import Q

            qs = qs.filter(
                Q(name__icontains=q) | Q(user__username__icontains=q)
            )
        status_val = (self.request.query_params.get("status") or "").strip()
        if status_val:
            qs = qs.filter(status=status_val)
        return qs.order_by("-created_at", "-id")

    def list(self, request, *args, **kwargs):
        """Admin service list. Never slice QS before paginate."""
        cache_key = None
        try:
            from core.app_cache import cache_get, cache_set, service_admin_list_key, get_cache_ttl
            params = {
                k: request.query_params.get(k) or ""
                for k in ("q", "q_search", "page", "page_size", "user_id", "status")
            }
            cache_key = service_admin_list_key(params)
            cached = cache_get(cache_key)
            if isinstance(cached, dict) and "results" in cached:
                return Response(cached)
        except Exception:
            logger.exception("admin services: cache read failed")
            cache_key = None

        qs = self.get_queryset()
        page = self.paginate_queryset(qs)
        serializer = GetServiceSerializer(page if page is not None else qs, many=True)
        if page is not None:
            resp = self.get_paginated_response(serializer.data)
            body = resp.data
        else:
            body = {"count": len(serializer.data), "next": None, "previous": None, "results": serializer.data}
            resp = Response(body)

        if cache_key is not None:
            try:
                from core.app_cache import cache_set, get_cache_ttl
                cache_set(cache_key, body, get_cache_ttl("service_admin"))
            except Exception:
                logger.exception("admin services: cache write failed")
        return resp

    def create(self, request, *args, **kwargs):
        """
        Create a service owned by a target user (admin impersonation).

        Required payload:
            user_id : int  — the owner of the new service
            name    : str  — unique service name (max 30)
            plan    : int  — Plan.id to bind

        Optional:
            network : int  — PrivateNetwork.id (must belong to the same user)
            read_only : bool
        """
        data = dict(request.data) if hasattr(request.data, "keys") else {}
        owner_id = data.get("user_id") or data.get("user")
        if not owner_id:
            return Response(
                {"error": _("user_id is required.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Validate owner exists
        try:
            from users.models import User

            owner = User.objects.get(pk=owner_id)
        except (User.DoesNotExist, ValueError, TypeError):
            return Response(
                {"error": _("Target user not found.")},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Validate plan
        plan_id = data.get("plan")
        if not plan_id:
            return Response(
                {"error": _("plan is required.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            from plans.models import Plan

            plan = Plan.objects.get(pk=plan_id)
        except (Plan.DoesNotExist, ValueError, TypeError):
            return Response(
                {"error": _("Plan not found.")},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Optional network — must belong to the target user if provided
        network_id = data.get("network")
        if network_id:
            try:
                PrivateNetwork.objects.get(pk=network_id, user_id=owner.pk)
            except (PrivateNetwork.DoesNotExist, ValueError, TypeError):
                return Response(
                    {"error": _(
                        "Network not found or does not belong to the target user."
                    )},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Build a clean payload
        from django.conf import settings as _dj_settings

        payload = {
            "name": (data.get("name") or "").strip(),
            "user": owner.pk,
            "plan": plan.pk,
            "network": network_id or None,
            "read_only": data.get("read_only", not _dj_settings.DEBUG),
            "status": SERVICE_STATUS_CHOICES.STOPPED.value,
        }
        if not payload["name"] or len(payload["name"]) > 30:
            return Response(
                {"error": _("name is required and must be ≤ 30 characters.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=payload)
        if serializer.is_valid():
            instance = serializer.save()
            try:
                from core.app_cache import invalidate_all_services
                invalidate_all_services()
            except Exception:
                pass
            return Response(
                {
                    "success": _("Service created."),
                    "id": str(instance.pk),
                    "pk": str(instance.pk),
                    "data": GetServiceSerializer(instance).data,
                },
                status=status.HTTP_201_CREATED,
            )
        return Response(
            {"error": _("Validation failed."), "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        data = GetServiceSerializer(instance).data
        try:
            data["storage"] = instance.storage_quota_summary()
        except Exception:
            pass
        return Response(data)

    def destroy(self, request, *args, **kwargs):
        if not _can_delete_services(request.user):
            return Response(
                {"result": "error", "detail": _("Missing permission services.delete.")},
                status=status.HTTP_403_FORBIDDEN,
            )
        service = self.get_object()
        from app_catalog.models import ApplicationInstanceService
        if ApplicationInstanceService.objects.filter(service=service).exists():
            return Response(
                {
                    "result": "error",
                    "detail": _("Catalog-managed services must be deleted through their ApplicationInstance."),
                    "code": "catalog_service_managed",
                },
                status=status.HTTP_409_CONFLICT,
            )
        status_now = str(getattr(service, "status", "") or "").lower().strip()
        blocked = {"queued", "deploying", "stopping", "running"}
        if status_now in blocked:
            return Response(
                {
                    "result": "error",
                    "detail": _(
                        "Service is '%(s)s'. Stop it and remove the runtime "
                        "before deleting the service."
                    )
                    % {"s": status_now},
                },
                status=status.HTTP_409_CONFLICT,
            )
        owner_id = getattr(service, "user_id", None)
        from deployments.common.exceptions import DeploymentLockError
        from services.signals import (
            ServiceDeletionConflict,
            delete_service_with_runtime_cleanup,
        )
        try:
            delete_service_with_runtime_cleanup(service.pk)
        except DeploymentLockError as exc:
            return Response(
                {"result": "error", "detail": str(exc.user_message), "code": exc.code},
                status=status.HTTP_409_CONFLICT,
            )
        except ServiceDeletionConflict as exc:
            return Response(
                {"result": "error", "detail": str(exc), "code": exc.code},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            from core.app_cache import invalidate_user_services, invalidate_all_services
            if owner_id:
                invalidate_user_services(owner_id)
            else:
                invalidate_all_services()
        except Exception:
            pass
        return Response(
            {"success": _("Service deleted.")}, status=status.HTTP_200_OK
        )


class AdminPrivateNetworkViewSet(ModelViewSet):
    """ /admin/networks/ — all networks for staff with networks.manage or services.manage """

    queryset = PrivateNetwork.objects.all().select_related("user")
    serializer_class = PrivateNetworkSerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, HasServicesViewRule]
    pagination_class = ServiceAdminPagination
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("update", "partial_update", "destroy", "create"):
            return [IsAuthenticated(), HasServicesManageRule()]
        return [IsAuthenticated(), HasServicesViewRule()]

    def get_queryset(self):
        qs = super().get_queryset()
        user_id = (
            self.request.query_params.get("user_id")
            or self.request.query_params.get("user")
        )
        if user_id:
            qs = qs.filter(user_id=user_id)
        return qs.order_by("-id")

    def create(self, request, *args, **kwargs):
        """Create network for a target user (user_id required)."""
        data = dict(request.data) if hasattr(request.data, "keys") else {}
        owner_id = data.get("user_id") or data.get("user")
        if not owner_id:
            return Response(
                {"error": _("user_id is required.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=data)
        if serializer.is_valid():
            serializer.save(user_id=owner_id)
            return Response(
                {"success": _("Private Network created."), "data": serializer.data},
                status=status.HTTP_201_CREATED,
            )
        return Response(
            {"error": _("Can not create network."), "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

class AdminVolumeViewSet(ModelViewSet):
    """ /admin/volumes/ — all volumes for staff with volumes.manage or services.manage """

    queryset = Volume.objects.all().select_related("user", "service")
    serializer_class = VolumeSerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, HasServicesViewRule]
    pagination_class = ServiceAdminPagination
    http_method_names = ["get", "post", "patch", "put", "delete", "head", "options"]

    def get_permissions(self):
        if self.action in ("update", "partial_update", "destroy", "create"):
            return [IsAuthenticated(), HasServicesManageRule()]
        return [IsAuthenticated(), HasServicesViewRule()]

    def get_queryset(self):
        qs = super().get_queryset()
        user_id = (
            self.request.query_params.get("user_id")
            or self.request.query_params.get("user")
        )
        service_id = self.request.query_params.get("service")
        if user_id:
            qs = qs.filter(user_id=user_id)
        if service_id:
            qs = qs.filter(service_id=service_id)
        return qs.order_by("-id")

    def create(self, request, *args, **kwargs):
        """Create volume owned by target user (from service or user_id)."""
        data = dict(request.data) if hasattr(request.data, "keys") else {}
        owner_id = data.get("user_id") or data.get("user")
        service_id = data.get("service")
        service_obj = None
        if service_id:
            try:
                service_obj = Service.objects.get(pk=service_id)
                owner_id = service_obj.user_id
            except Service.DoesNotExist:
                return Response(
                    {"error": _("Service not found.")},
                    status=status.HTTP_404_NOT_FOUND,
                )
        if not owner_id:
            return Response(
                {"error": _("user_id or service is required.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = self.get_serializer(data=data, context={"request": request})
        if not serializer.is_valid():
            return Response(
                {"error": _("Can not create Volume."), "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if service_obj is not None:
            ok, reason = _service_is_mutable(service_obj)
            if not ok:
                return Response({"error": reason}, status=status.HTTP_409_CONFLICT)
        instance = serializer.save(user_id=owner_id)
        return Response(
            {
                "success": _("Volume created."),
                "id": str(instance.pk),
                **self.get_serializer(instance).data,
            },
            status=status.HTTP_201_CREATED,
        )





def admin_start_service_apiview(request):
    """
    Admin: queue start for any user's service (requires services.manage).

    Body parameters
    ---------------
    service_id    : UUID  — required
    force_rebuild : bool  — optional (default false)
    """
    if not _can_manage_all_services(request.user):
        return Response(
            {"result": "error", "detail": _("Missing permission services.manage.")},
            status=status.HTTP_403_FORBIDDEN,
        )
    service_id = request.data.get("service_id", "")
    force_rebuild = str(request.data.get("force_rebuild", "")).lower() in (
        "1",
        "true",
        "yes",
    )
    teardown_error = None

    try:
        with transaction.atomic():
            service_item = Service.objects.select_for_update().get(id=service_id)
            from app_catalog.models import ApplicationInstanceService
            if ApplicationInstanceService.objects.filter(service_id=service_item.pk).exists():
                return Response(
                    {
                        "result": "error",
                        "code": "catalog_service_managed",
                        "detail": _("This service is managed by a Ready App. Use Start All or Stop All on the parent application."),
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            deploy_item = get_active_deploy(service_item)
            if deploy_item is None:
                return Response(
                    {"result": "error", "detail": _("This service has no active revision/deployment.")},
                    status=status.HTTP_409_CONFLICT,
                )

            if service_item.status in (
                SERVICE_STATUS_CHOICES.QUEUED,
                SERVICE_STATUS_CHOICES.DEPLOYING,
                SERVICE_STATUS_CHOICES.STOPPING,
            ):
                return Response(
                    {
                        "result": "error",
                        "detail": _(
                            "You can't start service in (queued, deploying, stopping) modes."
                        ),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            if getattr(deploy_item, "service_id", None) and not getattr(
                getattr(deploy_item, "service", None), "plan_id", None
            ):
                deploy_item = (
                    Deploy.objects.select_related("service", "service__plan").get(
                        pk=deploy_item.pk
                    )
                )
            else:
                try:
                    deploy_item = (
                        Deploy.objects.select_related("service", "service__plan").get(
                            pk=deploy_item.pk
                        )
                    )
                except Deploy.DoesNotExist:
                    pass

            platform = _resolve_platform(deploy_item)
            is_db = platform in DB_PLATFORMS

            cfg = _parse_deploy_config(getattr(deploy_item, "config", None))
            if cfg.get("platform") != platform:
                cfg["platform"] = platform
                Deploy.objects.filter(pk=deploy_item.pk).update(config=cfg)

            from services.lifecycle.rebuild import (
                fence_and_teardown_service_runtime,
                record_force_rebuild_teardown_failure,
            )
            from services.lifecycle import bump_lifecycle
            from deployments.core.state.manager import StateManager

            if force_rebuild:
                generation, teardown_error = fence_and_teardown_service_runtime(
                    service_item,
                    platform=platform,
                )
            else:
                generation = bump_lifecycle(
                    service_item.pk,
                    desired_state="running",
                )

            service_item.refresh_from_db(fields=["active_revision_id"])
            if teardown_error is not None:
                record_force_rebuild_teardown_failure(
                    service_item.pk,
                    deploy_item.pk,
                    expected_generation=generation,
                    error=teardown_error,
                )
            else:
                task_id = make_uuid4()
                StateManager.transition_service(
                    service_item.pk,
                    SERVICE_STATUS_CHOICES.QUEUED,
                    update_fields={
                        "deploy_started": timezone.now(),
                        "task_id": task_id,
                        "desired_state": "running",
                        "lifecycle_generation": generation,
                    },
                )

                Deploy.objects.filter(pk=deploy_item.pk).update(
                    status="pending",
                    stage="queued",
                    progress=0,
                    status_message="Rebuild queued."
                    if force_rebuild
                    else "Deployment queued.",
                    error_message="",
                    cancel_requested=False,
                    expected_lifecycle_generation=generation,
                    expected_active_revision_id=str(service_item.active_revision_id or ""),
                    worker_recovery_attempts=0,
                )

                if is_db:
                    transaction.on_commit(
                        functools.partial(
                            run_db_deploy.apply_async,
                            args=[str(deploy_item.id)],
                            task_id=task_id,
                        )
                    )
                else:
                    transaction.on_commit(
                        functools.partial(
                            start_service.apply_async,
                            args=[str(deploy_item.id)],
                            kwargs={"force_rebuild": True} if force_rebuild else {},
                            task_id=task_id,
                        )
                    )

    except Service.DoesNotExist:
        return Response(
            {
                "result": "error",
                "detail": _(f"Service with this ID:{service_id} not found."),
            },
            status=status.HTTP_404_NOT_FOUND,
        )
    except Exception as exc:
        from deployments.common.exceptions import DeploymentLockError

        if isinstance(exc, DeploymentLockError):
            return Response(
                {
                    "result": "error",
                    "code": exc.code,
                    "detail": str(exc.user_message),
                },
                status=status.HTTP_409_CONFLICT,
            )
        logger.exception("Admin service start failed for %s", service_id)
        return Response(
            {"result": "error", "detail": _("Could not queue the service operation.")},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if teardown_error is not None:
        return Response(
            {
                "result": "error",
                "code": "FORCE_REBUILD_TEARDOWN_FAILED",
                "detail": _(
                    "The previous runtime could not be removed safely. "
                    "The service was fenced and marked for reconciliation; "
                    "no new deployment was queued."
                ),
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    action_word = "Rebuild" if force_rebuild else "Start"
    return Response(
        {
            "result": "success",
            "detail": _(f"{action_word} queued."),
            "task_id": task_id,
        },
        status=status.HTTP_202_ACCEPTED,
    )


def admin_stop_service_apiview(request):
    if not _can_manage_all_services(request.user):
        return Response(
            {"result": "error", "detail": _("Missing permission services.manage.")},
            status=status.HTTP_403_FORBIDDEN,
        )
    service_id = request.data.get("service_id", "")

    try:
        with transaction.atomic():
            service_item = Service.objects.select_for_update().get(id=service_id)
            from app_catalog.models import ApplicationInstanceService
            if ApplicationInstanceService.objects.filter(service_id=service_item.pk).exists():
                return Response(
                    {
                        "result": "error",
                        "code": "catalog_service_managed",
                        "detail": _("This service is managed by a Ready App. Use Start All or Stop All on the parent application."),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            if service_item.status in (
                SERVICE_STATUS_CHOICES.QUEUED,
                SERVICE_STATUS_CHOICES.DEPLOYING,
                SERVICE_STATUS_CHOICES.STOPPING,
            ):
                return Response(
                    {
                        "result": "error",
                        "detail": _(
                            "You can't stop service in (queued, deploying, stopping) modes."
                        ),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            custom_task_id = make_uuid4()
            from services.lifecycle import bump_lifecycle
            from deployments.core.state.manager import StateManager

            generation = bump_lifecycle(service_item.pk, desired_state="stopped")
            StateManager.transition_service(
                service_item.pk,
                SERVICE_STATUS_CHOICES.STOPPING,
                update_fields={
                    "task_id": custom_task_id,
                    "deploy_started": timezone.now(),
                    "desired_state": "stopped",
                    "lifecycle_generation": generation,
                },
            )

            transaction.on_commit(
                lambda: stop_service.apply_async(
                    args=[str(service_id)],
                    kwargs={"expected_lifecycle_generation": generation},
                    task_id=custom_task_id,
                )
            )

    except Service.DoesNotExist:
        return Response(
            {
                "result": "error",
                "detail": _(f"Service with this ID:{service_id} not found."),
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(
        {"result": "success", "detail": _("Service stopped.")},
        status=status.HTTP_202_ACCEPTED,
    )


def _force_cancel_runtime_cleanup(service, *, container_name: str) -> dict:
    """Best-effort cleanup after forced deployment cancellation."""
    report = {"runtime": "docker-swarm" if swarm_enabled() else "docker", "services": [], "container": None, "images": [], "errors": []}
    if swarm_enabled():
        try:
            runtime = SwarmRuntime()
            for name in runtime.service_names_for_service(str(service.pk)):
                runtime.remove(name)
                report["services"].append({"name": name, "result": "removed"})
        except Exception as exc:
            report["errors"].append(f"swarm runtime: {exc}")
        return report

    try:
        client = Client()()
        try:
            c = client.containers.get(container_name)
            c.remove(force=True)
            report["container"] = "removed"
        except Exception as exc:
            report["container"] = "absent" if isinstance(exc, DockerNotFound) else "error"
            if report["container"] == "error":
                report["errors"].append(f"container: {exc}")
        for ref in (container_name, canonical_image_ref(container_name, "latest")):
            try:
                client.images.remove(ref, force=True)
                report["images"].append({"ref": ref, "result": "removed"})
            except Exception as exc:
                msg = str(exc).lower()
                result = "absent" if "not found" in msg or "no such image" in msg else f"error: {exc}"
                report["images"].append({"ref": ref, "result": result})
        return report
    except Exception as exc:
        report["errors"].append(f"docker client: {exc}")
        return report


def admin_purge_service_runtime_apiview(request):
    """
    Force-remove Docker container + image for a service so volumes can be
    attached / detached / deleted. Body: { "service_id": "<uuid>" }
    """
    if not _can_manage_all_services(request.user):
        return Response(
            {"result": "error", "detail": _("Missing permission services.manage.")},
            status=status.HTTP_403_FORBIDDEN,
        )
    service_id = request.data.get("service_id", "")
    if not service_id:
        return Response(
            {"result": "error", "detail": _("service_id is required.")},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        service = Service.objects.select_related("plan").get(pk=service_id)
        service = Service.objects.select_related("plan").get(pk=service.pk)
        from app_catalog.models import ApplicationInstanceService
        if ApplicationInstanceService.objects.filter(service_id=service.pk).exists():
            return Response(
                {
                    "result": "error",
                    "code": "catalog_service_managed",
                    "detail": _("This service is managed by a Ready App. Stop or delete the parent application instead."),
                },
                status=status.HTTP_409_CONFLICT,
            )
    except Service.DoesNotExist:
        return Response(
            {"result": "error", "detail": _("Service not found.")},
            status=status.HTTP_404_NOT_FOUND,
        )

    status_now = str(getattr(service, "status", "") or "").lower()
    if status_now in ("queued", "deploying", "stopping"):
        return Response(
            {
                "result": "error",
                "detail": _(
                    "Service is busy (%(s)s). Wait until it is stopped."
                )
                % {"s": status_now},
            },
            status=status.HTTP_409_CONFLICT,
        )

    try:
        report = _purge_service_runtime(service)
    except DeploymentLockError as exc:
        return Response(
            {
                "result": "error",
                "code": "service_busy",
                "detail": str(exc),
            },
            status=status.HTTP_409_CONFLICT,
        )
    runtime_ok = (
        all(item.get("result") in {"removed", "absent"} for item in report.get("services", []))
        if report.get("runtime") == "docker-swarm"
        else report.get("container") in {"removed", "absent"}
    )
    ok = runtime_ok and not report.get("errors") and all(
        str(item.get("result", "")) not in {"error", "retained"}
        for item in report.get("images", [])
    )
    return Response(
        {
            "result": "success" if ok else "partial",
            "detail": _("Service runtime and image cleanup finished."),
            "report": report,
            "mutable": _service_is_mutable(Service.objects.get(pk=service.pk))[0],
        },
        status=status.HTTP_200_OK,
    )


