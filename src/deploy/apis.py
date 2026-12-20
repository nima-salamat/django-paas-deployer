# deploy/apis.py
import functools
import hashlib
import json
import logging
import re
import os
import secrets
import shutil
import string
import tarfile
import tempfile
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, HttpResponse
from pathlib import Path
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes, action
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from auth_users.authentication import SessionJWTAuthentication as JWTAuthentication
from rest_framework.viewsets import ModelViewSet
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.decorators import action

from core.global_settings.config import SERVICE_STATUS_CHOICES
from deployments.celery.tasks import deploy as deploy_task
from deployments.celery.tasks import stop as stop_service
from deployments.celery.tasks import run_db_deploy  # DB platforms — NOT deploy.tasks
from deployments.core.swarm import SwarmRuntime
from deployments.core.db_deployer import (
    DB_PLATFORMS,
    DBDeployer,
    MUTABLE_DB_CONFIG_KEYS,
    validate_db_config,
)
from deployments.core.manager.client_manager import Client
from deployments.core.manager.container_manager import Container
from deployments.core.manager.image_manager import Image
from deployments.common.docker_identity import canonical_image_ref
from docker.errors import APIError, NotFound as DockerNotFound

from .models import Deploy, DeployLog, DeploymentStatusChoices
from deployments.common.config import sanitize_tenant_config
from deployments.application.cancel import CancelDeploymentUseCase
from deployments.infrastructure.django_cancellation import (
    DjangoDeploymentCancellationGateway,
)
from .serializers import DeployLogSerializer, DeploySerializer
from services.models import Service
from core.utils import make_uuid4
from core.throttling import GlobalIPRateThrottle, GlobalUserRateThrottle, ScopedRateThrottle
from services.revisioning import ensure_revision_for_deploy, get_active_deploy

logger = logging.getLogger(__name__)


def _shallow_request_data(data):
    """Build a mutable mapping without deep-copying UploadedFile objects."""
    if hasattr(data, "items"):
        return {key: value for key, value in data.items()}
    return dict(data)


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



def _normalize_db_credentials(cfg: dict, platform: str) -> dict:
    """
    Ensure MySQL/MariaDB always have a non-empty root_password when possible,
    and surface a clear error shape for missing secrets.

    Returns a shallow-copied cfg.  Does NOT invent passwords — only aliases
    password → root_password when root_password is blank.
    """
    out = dict(cfg or {})
    p = str(platform or out.get("platform") or "").strip().lower()
    if p in ("mysql", "mariadb"):
        root = str(out.get("root_password") or "").strip()
        pw = str(out.get("password") or "").strip()
        if not root and pw:
            out["root_password"] = pw
        # Keep password for MYSQL_PASSWORD (app user) if username is set
        if not pw and root and str(out.get("username") or "").strip():
            out["password"] = root
    return out


def _db_credential_audit(cfg: dict) -> dict:
    """Non-secret audit of which credential keys are present (for logs)."""
    keys = ("root_password", "password", "username", "database", "port")
    present = {}
    for k in keys:
        v = cfg.get(k)
        if v is None:
            present[k] = False
        elif isinstance(v, str):
            present[k] = bool(v.strip())
        else:
            present[k] = bool(v)
    return present

def _resolve_platform(deploy) -> str:
    """
    Resolve platform for routing DB vs app deploy tasks.

    Order: deploy.config["platform"] → service.plan.platform → "docker".
    """
    # Tenant config is never authoritative for execution class. The Plan
    # selected by the service determines the platform family and resource
    # boundary. This prevents switching an APP plan into a DB/custom runtime.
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
            logger.exception("Failed to resolve plan.platform for deploy %s", getattr(deploy, "pk", None))

    return "docker"


def _ensure_config_platform(deploy, platform: str) -> dict:
    """Persist platform onto deploy.config when missing so later starts stay correct."""
    cfg = _parse_deploy_config(getattr(deploy, "config", None))
    if cfg.get("platform") != platform:
        cfg["platform"] = platform
        Deploy.objects.filter(pk=deploy.pk).update(config=cfg)
    return cfg


class DeployPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


def _parse_cursor(value):
    if not value:
        return None
    dt = parse_datetime(value)
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt



def _require_deploy_service_action(deploy, user, action: str):
    """Owner OK; otherwise share rule `action` required. Returns Response or None."""
    service = getattr(deploy, "service", None)
    if service is None:
        return Response(
            {"result": "error", "detail": "Service not found.", "code": "share_permission_denied"},
            status=status.HTTP_404_NOT_FOUND,
        )
    if str(service.user_id) == str(user.id):
        return None
    from services.api.sharing import user_can_access_service
    allowed, _ = user_can_access_service(service, user, action=action)
    if not allowed:
        return Response(
            {
                "result": "error",
                "detail": f"You do not have permission ({action}) on this service.",
                "error": f"You do not have permission ({action}) on this service.",
                "code": "share_permission_denied",
                "action": action,
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    return None

def _queue_deploy_start(request, deploy):
    """Queue a normal fenced rollout for the requested deployment revision."""
    denied = _require_deploy_service_action(deploy, request.user, "can_start")
    if denied is not None:
        return denied

    task_id = str(uuid4())
    platform = _resolve_platform(deploy)
    is_db = platform in DB_PLATFORMS
    _ensure_config_platform(deploy, platform)

    # Validate database credentials before changing lifecycle state.
    if is_db:
        cfg = _normalize_db_credentials(
            _parse_deploy_config(getattr(deploy, "config", None)),
            platform,
        )
        if cfg != _parse_deploy_config(getattr(deploy, "config", None)):
            Deploy.objects.filter(pk=deploy.pk).update(config=cfg)
            deploy.config = cfg
        errors = validate_db_config(platform, cfg)
        audit = _db_credential_audit(cfg)
        logger.info(
            "DB deploy start precheck deploy=%s platform=%s audit=%s errors=%s",
            deploy.pk, platform, audit, errors,
        )
        if errors:
            return Response(
                {
                    "result": "error",
                    "detail": _("DB config validation failed: ") + "; ".join(errors),
                    "errors": errors,
                    "credential_audit": audit,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if platform in ("mysql", "mariadb") and not (
            str(cfg.get("root_password") or "").strip()
            or str(cfg.get("password") or "").strip()
        ):
            return Response(
                {
                    "result": "error",
                    "detail": _(
                        "MySQL/MariaDB deploy.config has no root_password/password. "
                        "Update credentials (update_db_config) before starting. "
                        "If the volume was already initialised with an empty root "
                        "password, rebuild with force_reinit=true."
                    ),
                    "credential_audit": audit,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    with transaction.atomic():
        service = (
            Service.objects.select_for_update()
            .select_related("plan")
            .get(pk=deploy.service_id)
        )
        from services.billing import service_has_start_credit

        if not service_has_start_credit(service):
            return Response(
                {
                    "result": "error",
                    "code": "INSUFFICIENT_BALANCE",
                    "detail": _("Your available credit is exhausted. Add credit before starting this paid service."),
                },
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )

        if service.status in (
            SERVICE_STATUS_CHOICES.QUEUED,
            SERVICE_STATUS_CHOICES.DEPLOYING,
            SERVICE_STATUS_CHOICES.STOPPING,
        ):
            return Response(
                {"result": "error", "detail": _("This service already has an active operation.")},
                status=status.HTTP_409_CONFLICT,
            )

        previous_active = get_active_deploy(service)
        previous_deploy_id = previous_active.pk if previous_active else None
        if previous_deploy_id == deploy.pk:
            previous_deploy_id = None
        from services.lifecycle import bump_lifecycle
        lifecycle_generation = bump_lifecycle(service.pk, desired_state="running")
        service.desired_state = "running"
        service.lifecycle_generation = lifecycle_generation

        from deployments.core.state.manager import StateManager
        StateManager.transition_service(
            service.pk, SERVICE_STATUS_CHOICES.QUEUED,
            update_fields={
                "deploy_started": timezone.now(),
                "task_id": task_id,
                "desired_state": "running",
                "lifecycle_generation": lifecycle_generation,
            },
        )
        StateManager.transition_deploy(
            deploy.pk, "pending",
            update_fields={
                "stage": "queued",
                "progress": 0,
                "status_message": "Deployment queued.",
                "error_message": "",
                "cancel_requested": False,
                "execution_task_id": task_id,
                "worker_heartbeat_at": None,
                "previous_deploy_id": previous_deploy_id,
                "expected_lifecycle_generation": lifecycle_generation,
                "expected_active_revision_id": str(service.active_revision_id or ""),
                "worker_recovery_attempts": 0,
            },
        )

        deploy_pk = str(deploy.pk)
        if is_db:
            transaction.on_commit(
                lambda: run_db_deploy.apply_async(args=[deploy_pk], task_id=task_id)
            )
        else:
            transaction.on_commit(
                lambda: deploy_task.apply_async(args=[deploy_pk], task_id=task_id)
            )

    return Response({"result": "success", "task_id": task_id}, status=status.HTTP_202_ACCEPTED)


class DeployViewSet(ModelViewSet):
    # Explicit parser contract for deployment JSON + ZIP uploads.
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [GlobalIPRateThrottle, GlobalUserRateThrottle, ScopedRateThrottle]
    throttle_scope = "deploy.action"
    throttle_rate = "20/min"
    queryset = Deploy.objects.all()
    serializer_class = DeploySerializer
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    pagination_class = DeployPagination

    def get_throttles(self):
        # History is polled independently of mutation actions.
        if getattr(self, "action", None) == "list":
            self.throttle_scope = "deploy.list"
            self.throttle_rate = "120/min"
        return super().get_throttles()

    def get_queryset(self):
        from django.db.models import Q
        from services.share_cleanup import active_group_ids_for_user
        from services.models import ServiceShare

        qs = super().get_queryset().select_related(
            "service", "service__user", "service__plan", "created_by"
        )
        user = self.request.user
        group_ids = active_group_ids_for_user(user)
        shared_service_ids = ServiceShare.objects.filter(
            is_active=True
        ).filter(
            Q(target_user=user) | Q(group_id__in=group_ids)
        ).values_list("service_id", flat=True)
        return qs.filter(Q(service__user=user) | Q(service_id__in=shared_service_ids)).distinct()

    def perform_create(self, serializer):
        """Hard gate: non-owners need can_deploy_add (defense in depth)."""
        service = serializer.validated_data.get("service")
        user = self.request.user
        if service is None:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({"service": "Service is required."})
        if str(service.user_id) != str(user.id):
            from services.api.sharing import user_can_access_service
            from rest_framework.exceptions import PermissionDenied
            allowed, _share = user_can_access_service(service, user, action="can_deploy_add")
            if not allowed:
                raise PermissionDenied(
                    "You do not have permission to add deploys on this shared service."
                )
        serializer.save(created_by=user)


    def list(self, request, *args, **kwargs):
        from django.utils.dateparse import parse_datetime
        service_id = request.query_params.get("service_id", "")
        status_f = (request.query_params.get("status") or "").strip()
        stage_f = (request.query_params.get("stage") or "").strip()
        q = (request.query_params.get("q") or "").strip()
        created_by = (request.query_params.get("created_by") or "").strip()
        from_ts = parse_datetime(request.query_params.get("from") or "") if request.query_params.get("from") else None
        to_ts = parse_datetime(request.query_params.get("to") or "") if request.query_params.get("to") else None
        ordering = (request.query_params.get("ordering") or "-created_at").strip()
        allowed_ordering = {"created_at", "-created_at", "status", "-status"}
        if ordering not in allowed_ordering:
            ordering = "-created_at"
        queryset = self.get_queryset().order_by(ordering)
        if service_id:
            queryset = queryset.filter(service=service_id)
        if status_f:
            queryset = queryset.filter(status=status_f)
        if stage_f:
            queryset = queryset.filter(stage=stage_f)
        if q:
            queryset = queryset.filter(name__icontains=q)
        if created_by:
            queryset = queryset.filter(created_by_id=created_by)
        if from_ts:
            queryset = queryset.filter(created_at__gte=from_ts)
        if to_ts:
            queryset = queryset.filter(created_at__lte=to_ts)

        page = self.paginate_queryset(queryset=queryset)
        serializer = self.get_serializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    def create(self, request, *args, **kwargs):
        service_id = request.data.get("service")
        if not service_id:
            return Response(
                {"error": _("Service is required.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            service = Service.objects.select_related("user", "plan").get(pk=service_id)
        except Service.DoesNotExist:
            return Response(
                {"error": _("Service not found.")},
                status=status.HTTP_404_NOT_FOUND,
            )

        is_owner = str(service.user_id) == str(request.user.id)

        # Non-owners MUST have can_deploy_add — no staff bypass on shared services.
        if not is_owner:
            from services.api.sharing import user_can_access_service
            allowed, share = user_can_access_service(
                service, request.user, action="can_deploy_add"
            )
            if not allowed:
                return Response(
                    {
                        "error": _("You do not have permission to add deploys on this shared service."),
                        "code": "share_permission_denied",
                        "action": "can_deploy_add",
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        from deploy.daily_limits import assert_daily_deploy_allowed
        ok_lim, lim_msg, used, limit = assert_daily_deploy_allowed(service, request.user)
        if not ok_lim:
            return Response(
                {"error": lim_msg, "used": used, "limit": limit},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # Build a shallow mutable mapping. QueryDict.copy() deep-copies
        # UploadedFile internals and can fail on BufferedRandom-backed files.
        data = _shallow_request_data(request.data)

        service_id = data.get("service") or request.data.get("service")
        # Read config from the original request first (preserves nested dicts).
        raw_config = request.data.get("config")
        if raw_config is None:
            raw_config = data.get("config")
        cfg = {}

        if isinstance(raw_config, dict):
            cfg = dict(raw_config)
        elif isinstance(raw_config, str) and raw_config.strip():
            import json
            try:
                parsed = json.loads(raw_config)
                if isinstance(parsed, dict):
                    cfg = parsed
            except Exception:
                logger.warning("Deploy create: config JSON parse failed")

        if not cfg:
            for key, value in request.data.items():
                key_str = str(key)
                if key_str.startswith("config[") and key_str.endswith("]"):
                    sub_key = key_str[7:-1]
                    cfg[sub_key] = value

        if not cfg.get("platform") and service_id:
            try:
                service = Service.objects.select_related("plan").get(pk=service_id)
                if service.plan and getattr(service.plan, "platform", None):
                    cfg["platform"] = str(service.plan.platform).strip().lower()
            except Service.DoesNotExist:
                pass

        plan_platform = str(getattr(getattr(service, "plan", None), "platform", "") or "").strip().lower()
        requested_platform = str(cfg.get("platform") or "").strip().lower()
        platform = plan_platform or requested_platform
        # The request may select a framework inside the plan family, but it
        # cannot change the execution family itself.
        cfg["platform"] = platform
        if platform in DB_PLATFORMS:
            cfg = _normalize_db_credentials(cfg, platform)
            errors = validate_db_config(platform, cfg)
            if errors:
                logger.warning(
                    "DB deploy create rejected: platform=%s audit=%s errors=%s",
                    platform, _db_credential_audit(cfg), errors,
                )
                return Response(
                    {
                        "error": _("DB config validation failed."),
                        "errors": errors,
                        "credential_audit": _db_credential_audit(cfg),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Hard assert: MySQL must never be saved without a root secret.
            if platform in ("mysql", "mariadb"):
                if not str(cfg.get("root_password") or cfg.get("password") or "").strip():
                    return Response(
                        {
                            "error": _(
                                "MySQL/MariaDB requires root_password or password. "
                                "Without it the container starts with an empty root "
                                "password and ignores your credentials."
                            ),
                            "credential_audit": _db_credential_audit(cfg),
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        data["config"] = sanitize_tenant_config(cfg)
        cfg = data["config"]
        logger.info(
            "Deploy create config ready platform=%s audit=%s keys=%s",
            platform or "?",
            _db_credential_audit(cfg) if platform in DB_PLATFORMS else {},
            sorted(cfg.keys()),
        )

        serializer = self.get_serializer(data=data)
        if serializer.is_valid():
            # perform_create re-checks can_deploy_add and sets created_by
            self.perform_create(serializer)
            deploy = serializer.instance
            # Verify secrets actually persisted (catch serializer/field bugs).
            if platform in ("mysql", "mariadb"):
                saved = _parse_deploy_config(getattr(deploy, "config", None))
                if not str(saved.get("root_password") or saved.get("password") or "").strip():
                    logger.error(
                        "Deploy %s saved WITHOUT passwords after create! audit=%s",
                        deploy.pk, _db_credential_audit(saved),
                    )
                    deploy.delete()
                    return Response(
                        {
                            "error": _(
                                "Internal error: passwords were not persisted to "
                                "deploy.config. Deploy was not created."
                            ),
                        },
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    )
            return Response(
                {"success": _("Deploy created."), "deploy": self.get_serializer(deploy).data},
                status=status.HTTP_201_CREATED,
            )

        return Response(
            {"error": _("Can not deploy."), "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @action(detail=True, methods=["post"])  # POST /deploy/<pk>/start/
    def start(self, request, pk=None):
        deploy = get_object_or_404(
            self.get_queryset().select_related("service", "service__plan"),
            pk=pk,
        )
        return _queue_deploy_start(request, deploy)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        deploy = get_object_or_404(self.get_queryset(), pk=pk)
        denied = _require_deploy_service_action(deploy, request.user, "can_stop")
        if denied is not None:
            return denied

        result = CancelDeploymentUseCase(
            DjangoDeploymentCancellationGateway()
        ).execute(deploy.pk)

        # Do not SIGTERM the worker immediately. The deployment worker owns
        # Docker/build cleanup and needs a chance to observe the cancellation
        # token, close an active build stream, stop the replacement container,
        # restore the previous release, and commit the terminal event.
        # ``task_id`` is still returned for operator observability.
        revoke_result = (
            "deferred_to_worker"
            if result.execution_task_id
            else "no_task"
        )

        return Response(
            {
                "result": "success",
                "detail": _(f"Deployment {deploy.name} cancelled."),
                "previous_status": result.decision.previous_status,
                "task_revoke": revoke_result,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"])
    def redeploy(self, request, pk=None):
        return self.start(request, pk)

    @action(detail=True, methods=["get"])
    def logs(self, request, pk=None):
        deploy = get_object_or_404(self.get_queryset(), pk=pk)
        service = deploy.service
        denied = _require_deploy_service_action(deploy, request.user, "can_view_deploy_logs")
        if denied is not None:
            return denied
        return deploy_logs_apiview(request, pk)


    @action(detail=True, methods=["get"], url_path="logs/export")
    def export_logs(self, request, pk=None):
        return deploy_logs_export_apiview(request, pk)

    @action(detail=True, methods=["post"])
    def rollback(self, request, pk=None):
        """Queue a rollback to the previous successfully promoted immutable Release."""
        deploy = get_object_or_404(
            self.get_queryset().select_related("service", "service__plan"),
            pk=pk,
        )
        denied = _require_deploy_service_action(deploy, request.user, "can_rebuild")
        if denied is not None:
            return denied

        from deploy.models import Release
        from deployments.core.state.manager import StateManager
        from services.lifecycle import bump_lifecycle
        from services.lifecycle.authority import get_authoritative_deploy

        task_id = make_uuid4()
        try:
            with transaction.atomic():
                service = (
                    Service.objects.select_for_update()
                    .select_related("plan")
                    .get(pk=deploy.service_id)
                )
                from services.billing import service_has_start_credit

                if not service_has_start_credit(service):
                    return Response(
                        {
                            "result": "error",
                            "code": "INSUFFICIENT_BALANCE",
                            "detail": _("Available credit is exhausted. Add credit before rolling back this paid service."),
                        },
                        status=status.HTTP_402_PAYMENT_REQUIRED,
                    )
                if service.status in (
                    SERVICE_STATUS_CHOICES.QUEUED,
                    SERVICE_STATUS_CHOICES.DEPLOYING,
                    SERVICE_STATUS_CHOICES.STOPPING,
                ):
                    return Response(
                        {"result": "error", "detail": _("The service already has an active lifecycle operation.")},
                        status=status.HTTP_409_CONFLICT,
                    )
                if (
                    service.status == SERVICE_STATUS_CHOICES.STOPPED
                    or str(service.desired_state or "").lower() == "stopped"
                ):
                    return Response(
                        {"result": "error", "detail": _("Start the service before requesting a release rollback.")},
                        status=status.HTTP_409_CONFLICT,
                    )

                active_deploy = get_authoritative_deploy(service)
                if active_deploy is None or str(active_deploy.pk) != str(deploy.pk):
                    return Response(
                        {
                            "result": "error",
                            "code": "ROLLBACK_DEPLOYMENT_NOT_ACTIVE",
                            "detail": _("Rollback must be requested from the currently active deployment."),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                active_deploy = (
                    Deploy.objects.select_for_update()
                    .select_related(
                        "release_reference",
                        "release_reference__revision",
                        "release_reference__artifact",
                    )
                    .get(pk=active_deploy.pk)
                )
                active_revision_id = str(
                    getattr(service, "active_revision_id", None)
                    or active_deploy.revision_id
                    or ""
                )
                current_release = (
                    Release.objects.select_for_update()
                    .filter(
                        service_id=service.pk,
                        revision_id=active_revision_id,
                        status="promoted",
                    )
                    .select_related(
                        "revision",
                        "artifact",
                        "previous_release",
                        "previous_release__revision",
                        "previous_release__artifact",
                    )
                    .order_by("-promoted_at", "-created_at")
                    .first()
                )
                # Compatibility bridge for services that predate the Release
                # registry. Never prefer a historical relation if it is retired.
                if (
                    current_release is None
                    and getattr(active_deploy, "release_reference_id", None)
                    and active_deploy.release_reference.status == "promoted"
                ):
                    current_release = active_deploy.release_reference

                target_release = getattr(current_release, "previous_release", None)
                if (
                    current_release is None
                    or current_release.status != "promoted"
                    or target_release is None
                    or target_release.service_id != service.pk
                    or target_release.promoted_at is None
                    or target_release.artifact_id is None
                    or not str(getattr(target_release.artifact, "image_ref", "") or "").strip()
                ):
                    return Response(
                        {
                            "result": "error",
                            "code": "ROLLBACK_RELEASE_UNAVAILABLE",
                            "detail": _("No previously promoted immutable release is available for rollback."),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                from deployments.infrastructure.django_runtime import DjangoRuntimeSelectionResolver
                from deployments.runtime.contract import RuntimeBackend

                rollback_selection = DjangoRuntimeSelectionResolver().resolve(
                    service=service,
                    revision=target_release.revision,
                    deployment=active_deploy,
                    probe=False,
                )
                if rollback_selection.backend != RuntimeBackend.SWARM.value:
                    return Response(
                        {
                            "result": "error",
                            "code": "ROLLBACK_RUNTIME_UNSUPPORTED",
                            "detail": _("Immutable release rollback is currently supported only by the native Swarm runtime."),
                            "runtime_backend": rollback_selection.backend,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                generation = bump_lifecycle(service.pk, desired_state="running")
                now = timezone.now()

                # Release is immutable, including its previous_release pointer.
                # Re-activating the historical target Release directly would
                # preserve its old parent and break the chronological rollback
                # chain on the next rollback. Create a new immutable Release
                # identity that reuses the target artifact/spec but points to
                # the release that is active immediately before this rollback.
                rollback_release_id = hashlib.sha256(
                    (
                        f"rollback:{task_id}:"
                        f"{target_release.identity_fingerprint}:"
                        f"{current_release.pk}"
                    ).encode("utf-8")
                ).hexdigest()
                rollback_release = Release.objects.create(
                    service=service,
                    revision=target_release.revision,
                    artifact=target_release.artifact,
                    identity_fingerprint=rollback_release_id,
                    runtime_spec=dict(target_release.runtime_spec or {}),
                    rollout_policy=dict(target_release.rollout_policy or {}),
                    health_policy=dict(target_release.health_policy or {}),
                    release_command=dict(target_release.release_command or {}),
                    previous_release=current_release,
                    status="ready",
                    provenance={
                        **dict(target_release.provenance or {}),
                        "rollback_operation_id": str(task_id),
                        "restores_release_id": str(target_release.pk),
                        "rollback_previous_release_id": str(current_release.pk),
                    },
                    created_by=request.user,
                )

                rollback_deploy = Deploy.objects.create(
                    name=f"rollback-{uuid4().hex[:12]}",
                    service=service,
                    revision=target_release.revision,
                    created_by=request.user,
                    version=active_deploy.version,
                    config=dict(target_release.revision.config_snapshot or {}),
                    expected_lifecycle_generation=int(generation),
                    expected_active_revision_id=str(service.active_revision_id or ""),
                    status=DeploymentStatusChoices.PENDING,
                    stage="queued",
                    progress=0,
                    status_message="Rollback queued for the previous immutable release.",
                    rollback_status="pending",
                    execution_task_id=str(task_id),
                    previous_deploy=active_deploy,
                    release_reference=rollback_release,
                    artifact=target_release.artifact,
                    image_ref=target_release.artifact.image_ref,
                    image_digest=target_release.artifact.digest,
                    runtime_revision_id=str(target_release.revision_id),
                    runtime_spec=dict(target_release.runtime_spec or {}),
                    source_revision=str((target_release.provenance or {}).get("source_digest") or ""),
                    operation="rollback",
                    operation_started_at=now,
                    operation_resource_id=str(rollback_release.pk),
                    operation_previous_resource_id=str(current_release.pk),
                    recovery_metadata={
                        "expected_lifecycle_generation": int(generation),
                        "expected_previous_deploy_id": str(active_deploy.pk),
                        "expected_active_revision_id": str(service.active_revision_id or ""),
                        "target_release_id": str(rollback_release.pk),
                        "restores_release_id": str(target_release.pk),
                    },
                )

                StateManager.transition_service(
                    service.pk,
                    SERVICE_STATUS_CHOICES.QUEUED,
                    update_fields={
                        "desired_state": "running",
                        "lifecycle_generation": generation,
                        "task_id": str(task_id),
                        "deploy_started": now,
                    },
                )
                active_deploy.rollback_status = "pending"
                active_deploy.save(update_fields=["rollback_status"])

                from deployments.celery.tasks import rollback_deployment as rollback_task
                rollback_deploy_id = str(rollback_deploy.pk)

                def _enqueue_rollback() -> None:
                    try:
                        rollback_task.apply_async(
                            args=[rollback_deploy_id],
                            kwargs={
                                "expected_lifecycle_generation": generation,
                                "expected_previous_deploy_id": str(active_deploy.pk),
                            },
                            task_id=str(task_id),
                            retry=True,
                            retry_policy={
                                "max_retries": 5,
                                "interval_start": 0,
                                "interval_step": 0.5,
                                "interval_max": 3,
                            },
                        )
                    except Exception:
                        logger.exception(
                            "Failed to enqueue rollback attempt=%s service=%s; "
                            "the durable pending attempt remains available for recovery.",
                            rollback_deploy_id,
                            service.pk,
                        )

                transaction.on_commit(_enqueue_rollback)
        except Exception:
            logger.exception("Could not queue release rollback for deploy=%s.", deploy.pk)
            return Response(
                {"result": "error", "detail": _("Could not queue rollback.")},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {
                "result": "success",
                "detail": _("Rollback queued."),
                "task_id": str(task_id),
                "deployment_id": rollback_deploy_id,
                "target_release_id": str(rollback_release.pk),
                "restores_release_id": str(target_release.pk),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=["post"])
    def rebuild(self, request, pk=None):
        """
        Force rebuild: tear down the existing container (and image for app
        platforms), then queue a fresh deploy.

        DB platforms: remove container only (volumes preserved), then run_db_deploy.
        App platforms: remove container + image, then full rebuild from zip.

        Query params (DB platforms only):
          ?force_reinit=true  wipe the data volume(s) so the database
                              reinitialises from scratch.  Use this when
                              a previous deploy failed mid-init and left
                              corrupt data — symptoms include mysqld
                              crashing silently within seconds of startup,
                              or repeated container restarts with no
                              clear error message.
        """
        deploy = get_object_or_404(self.get_queryset().select_related("service"), pk=pk)
        service = deploy.service
        if str(service.user_id) != str(request.user.id):
            from services.share_permissions import assert_share_action, SharePermissionError
            try:
                assert_share_action(service, request.user, "can_rebuild")
            except SharePermissionError as e:
                return Response({"error": str(e)}, status=status.HTTP_403_FORBIDDEN)

            from deploy.daily_limits import assert_daily_deploy_allowed
            ok_lim, lim_msg, used, limit = assert_daily_deploy_allowed(service, request.user)
            if not ok_lim:
                return Response(
                    {"error": lim_msg, "used": used, "limit": limit},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )

        deploy = get_object_or_404(
            self.get_queryset().select_related("service", "service__plan"),
            pk=pk,
        )
        # share can_rebuild already enforced above for non-owners

        task_id = str(uuid4())
        platform = _resolve_platform(deploy)
        is_db = platform in DB_PLATFORMS
        _ensure_config_platform(deploy, platform)

        # force_reinit is only meaningful for DB platforms.  Parse it
        # leniently so callers can pass true/1/yes.
        force_reinit_raw = (
            request.query_params.get("force_reinit")
            if hasattr(request, "query_params")
            else None
        )
        force_reinit = is_db and str(force_reinit_raw or "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        if force_reinit_raw and not is_db:
            return Response(
                {
                    "result": "error",
                    "detail": _(
                        "force_reinit is only supported for database-platform "
                        "deploys."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # IMPORTANT: mark the service as STOPPING in a committed transaction
        # BEFORE touching Docker. Docker emits a `kill`/`die` event when the
        # old container is stopped/removed. If STOPPING is still uncommitted,
        # the event consumer can see RUNNING/SUCCEEDED and incorrectly record
        # `container_exit` as a deployment failure.
        with transaction.atomic():
            service = (
                Service.objects.select_for_update()
                .select_related("plan")
                .get(pk=deploy.service_id)
            )
            # Rebuild tears down a healthy runtime before it creates the
            # replacement. Reject it before STOPPING or Docker mutation when
            # prepaid credit is empty; the worker repeats the guard at launch.
            from services.billing import service_has_start_credit

            if not service_has_start_credit(service):
                return Response(
                    {
                        "result": "error",
                        "code": "INSUFFICIENT_BALANCE",
                        "detail": _("Available credit is exhausted. Add credit before rebuilding this paid service."),
                    },
                    status=status.HTTP_402_PAYMENT_REQUIRED,
                )
            if service.status in (
                SERVICE_STATUS_CHOICES.QUEUED,
                SERVICE_STATUS_CHOICES.DEPLOYING,
                SERVICE_STATUS_CHOICES.STOPPING,
            ):
                return Response(
                    {"result": "error", "detail": _("Service already has an active operation.")},
                    status=status.HTTP_409_CONFLICT,
                )

            from deployments.core.state.manager import StateManager
            from services.lifecycle import bump_lifecycle

            # Every rebuild, including one from an already-stopped service,
            # records a fenced teardown intent before Docker is touched. This
            # removes the old STOPPED/STOPPING timing dependency on the event
            # consumer and monitor.
            teardown_generation = bump_lifecycle(
                service.pk,
                desired_state="stopped",
            )
            StateManager.transition_service(
                service.pk,
                SERVICE_STATUS_CHOICES.STOPPING,
                update_fields={
                    "task_id": task_id,
                    "deploy_started": timezone.now(),
                    "desired_state": "stopped",
                    "lifecycle_generation": teardown_generation,
                },
            )
            StateManager.transition_deploy(
                deploy.pk, "pending",
                update_fields={
                    "stage": "rebuild_teardown",
                    "progress": 0,
                    "status_message": "Stopping the previous container before rebuild.",
                    "error_message": "",
                    "cancel_requested": False,
                    "execution_task_id": task_id,
                },
            )

        container_name = service.get_docker_service_name()
        teardown_error = None
        for attempt in range(1, 3):
            try:
                if is_db:
                    DBDeployer().remove(container_name, service_id=str(service.pk))
                else:
                    SwarmRuntime().remove_service_group(str(service.pk))
                teardown_error = None
                break
            except Exception as exc:
                teardown_error = exc
                logger.warning(
                    "rebuild teardown attempt %s/2 failed for '%s': %s",
                    attempt, container_name, exc,
                )

        if teardown_error is not None and not is_db:
            # Last-resort idempotent cleanup is intentionally limited to app
            # containers. DBDeployer.remove() validates platform/service owner
            # labels before stopping or deleting a database. Falling back to a
            # generic Container(name) here would bypass that ownership fence
            # precisely when it rejected a suspicious same-name runtime.
            try:
                SwarmRuntime().remove_service_group(str(service.pk))
                Image.remove_by_name(container_name)
                Image.remove_by_name(canonical_image_ref(container_name, "latest"))
                teardown_error = None
            except Exception as exc:
                logger.exception(
                    "rebuild teardown final cleanup failed for '%s'",
                    container_name,
                )
                teardown_error = exc

        if teardown_error is not None:
            # Teardown failures are platform-side operation failures, not raw
            # Python/Docker strings for the browser. Preserve the exception in
            # logs while exposing an actionable, structured deployment error.
            from deployments.common.exceptions import to_deployment_error

            translated = to_deployment_error(teardown_error, stage="rebuild_teardown")
            logger.exception(
                "Rebuild teardown failed deploy=%s code=%s technical=%s",
                deploy.pk, translated.code, translated.technical_message,
            )
            from deployments.core.state.manager import StateManager
            StateManager.transition_deploy(
                deploy.pk, "failed",
                update_fields={
                    "stage": "rebuild_teardown",
                    "progress": 100,
                    "status_message": translated.user_message,
                    "error_message": translated.user_message,
                },
            )
            failed_service = Service.objects.select_for_update().get(pk=service.pk)
            if failed_service.status == SERVICE_STATUS_CHOICES.STOPPING:
                StateManager.transition_service(
                    failed_service.pk,
                    SERVICE_STATUS_CHOICES.FAILED,
                    update_fields={"task_id": None, "deploy_started": None},
                )
            return Response(
                {
                    "result": "error",
                    "detail": translated.user_message,
                    "error_code": translated.code,
                    "error_category": translated.category,
                    "stage": translated.stage,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Docker teardown is complete. Now commit the queued state and only
        # then enqueue the new worker. This prevents a second rebuild/start
        # from racing the container removal.
        with transaction.atomic():
            service = Service.objects.select_for_update().get(pk=service.pk)
            if int(service.lifecycle_generation or 0) != int(teardown_generation):
                return Response(
                    {
                        "result": "error",
                        "code": "STALE_REBUILD_OPERATION",
                        "detail": _("The service lifecycle changed during rebuild teardown. No new deployment was queued."),
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            if service.status == SERVICE_STATUS_CHOICES.STOPPING:
                StateManager.transition_service(
                    service.pk,
                    SERVICE_STATUS_CHOICES.STOPPED,
                    update_fields={
                        "desired_state": "stopped",
                        "task_id": None,
                        "deploy_started": None,
                    },
                )
            elif service.status != SERVICE_STATUS_CHOICES.STOPPED:
                return Response(
                    {
                        "result": "error",
                        "detail": _("The previous runtime did not reach a stopped state. Rebuild was not queued."),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            previous_active = get_active_deploy(service)
            previous_deploy_id = previous_active.pk if previous_active else None
            if previous_deploy_id == deploy.pk:
                previous_deploy_id = None
            from deployments.core.state.manager import StateManager
            from services.lifecycle import bump_lifecycle

            execution_generation = bump_lifecycle(
                service.pk,
                desired_state="running",
            )
            StateManager.transition_service(
                service.pk,
                SERVICE_STATUS_CHOICES.QUEUED,
                update_fields={
                    "deploy_started": timezone.now(),
                    "task_id": task_id,
                    "desired_state": "running",
                    "lifecycle_generation": execution_generation,
                },
            )
            StateManager.transition_deploy(
                deploy.pk, "pending",
                update_fields={
                    "stage": "queued",
                    "progress": 0,
                    "status_message": (
                        "Rebuild queued (force_reinit=true — volumes will be wiped)."
                        if force_reinit
                        else "Rebuild queued."
                    ),
                    "error_message": "",
                    "cancel_requested": False,
                    "execution_task_id": task_id,
                    "worker_heartbeat_at": None,
                    "previous_deploy_id": previous_deploy_id,
                    "expected_lifecycle_generation": execution_generation,
                    "expected_active_revision_id": str(service.active_revision_id or ""),
                    "worker_recovery_attempts": 0,
                },
            )

            deploy_pk = str(deploy.pk)
            if is_db:
                transaction.on_commit(
                    lambda: run_db_deploy.apply_async(
                        args=[deploy_pk],
                        kwargs={"force_reinit": force_reinit},
                        task_id=task_id,
                    )
                )
            else:
                transaction.on_commit(
                    lambda: deploy_task.apply_async(args=[deploy_pk], task_id=task_id)
                )

        return Response(
            {
                "result": "success",
                "task_id": task_id,
                "force_reinit": force_reinit,
                "detail": _(
                    "Rebuild queued (force_reinit=true — volumes will be wiped)."
                    if force_reinit
                    else "Rebuild queued."
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=["patch"])
    def update_db_config(self, request, pk=None):
        """
        Safely update DB credentials in Deploy.config.
        Allowed keys: root_password, password, username, database, port, env.
        Does NOT restart — call /rebuild/ to apply.
        """
        deploy = get_object_or_404(
            self.get_queryset().select_related("service", "service__plan"),
            pk=pk,
        )
        # Need change_config OR edit on this deploy
        from services.share_permissions import can_mutate_deploy
        is_owner = str(deploy.service.user_id) == str(request.user.id)
        if not is_owner:
            from services.api.sharing import user_can_access_service
            ok_cfg, _ = user_can_access_service(deploy.service, request.user, "can_change_config")
            ok_edit = can_mutate_deploy(deploy, request.user, action="can_deploy_edit")
            if not (ok_cfg or ok_edit):
                return Response(
                    {
                        "result": "error",
                        "detail": _("You do not have permission to update DB config."),
                        "code": "share_permission_denied",
                        "action": "can_change_config",
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        platform = _resolve_platform(deploy)
        if platform not in DB_PLATFORMS:
            return Response(
                {"result": "error", "detail": _("This deploy is not a DB platform.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from services.revisioning import ensure_revision_for_deploy, materialize_revision_config

        # A config edit is a new immutable execution revision. Materialize the
        # current revision first so masked Secret references are decrypted in
        # memory and never treated as replacement passwords.
        try:
            with transaction.atomic():
                locked = (
                    Deploy.objects.select_for_update()
                    .select_related("service", "revision")
                    .get(pk=deploy.pk)
                )
                service = Service.objects.select_for_update().get(pk=locked.service_id)
                if service.status in (
                    SERVICE_STATUS_CHOICES.QUEUED,
                    SERVICE_STATUS_CHOICES.DEPLOYING,
                    SERVICE_STATUS_CHOICES.STOPPING,
                ) or str(locked.status).lower() in {"pending", "running", "rolling_back"}:
                    return Response(
                        {"result": "error", "detail": _("Database configuration cannot change while a deployment is active.")},
                        status=status.HTTP_409_CONFLICT,
                    )
                cfg = (
                    materialize_revision_config(locked.revision)
                    if locked.revision_id
                    else _parse_deploy_config(getattr(locked, "config", None))
                )

                # Empty/null password sentinels mean "unchanged" because
                # secret values are intentionally never pre-filled in forms.
                # Non-secret empty fields remain explicit clear operations.
                password_keys = {"password", "root_password"}
                updates = {}
                for key, value in request.data.items():
                    if key not in MUTABLE_DB_CONFIG_KEYS:
                        continue
                    if key in password_keys and value in (None, "", "__unchanged__"):
                        continue
                    updates[key] = value
                if not updates:
                    return Response(
                        {
                            "result": "error",
                            "detail": _(
                                "No valid fields provided. "
                                f"Allowed: {', '.join(sorted(MUTABLE_DB_CONFIG_KEYS))}."
                            ),
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                # Official Postgres/Mongo/Oracle image environment variables
                # initialize an empty data directory; changing them does not
                # rotate credentials in an existing persistent database.
                # MySQL/MariaDB have an explicit in-database reconciler. Redis
                # supports password rotation through its managed requirepass
                # command, but has no username/database mutation contract here.
                relational_credential_keys = {
                    "username", "password", "root_password", "database",
                }
                unsupported_mutations = set()
                if platform in {"postgres", "postgresql", "mongodb", "mongo", "oracle"}:
                    unsupported_mutations.update(
                        set(updates).intersection(relational_credential_keys)
                    )
                elif platform == "redis":
                    unsupported_mutations.update(
                        set(updates).intersection({"username", "database"})
                    )

                env_update = updates.get("env")
                if isinstance(env_update, (dict, list, tuple)):
                    # Credential changes must use the engine's explicit
                    # top-level reconciliation contract. Inspect nested keys
                    # and embedded DSN/URL values so an innocuous key name
                    # such as URL cannot bypass the rotation capability gate.
                    sensitive_env_tokens = (
                        "password", "passwd", "pwd", "secret", "token",
                        "database_url", "connection", "dsn", "credential",
                        "api_key", "apikey", "authorization", "private_key",
                    )

                    def _sensitive_env_paths(value, prefix="env"):
                        found = []
                        if isinstance(value, dict):
                            for key, item in value.items():
                                key_path = f"{prefix}.{key}"
                                normalized_key = str(key).lower().replace("-", "_")
                                if any(token in normalized_key for token in sensitive_env_tokens):
                                    found.append(key_path)
                                else:
                                    found.extend(_sensitive_env_paths(item, key_path))
                        elif isinstance(value, (list, tuple)):
                            for index, item in enumerate(value):
                                found.extend(_sensitive_env_paths(item, f"{prefix}[{index}]"))
                        elif isinstance(value, str):
                            if re.search(
                                r"(?i)\b(?:password|passwd|pwd)\s*=\s*[^;\s]+",
                                value,
                            ) or re.search(
                                r"(?i)[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@",
                                value,
                            ):
                                found.append(prefix)
                        return found

                    unsupported_mutations.update(_sensitive_env_paths(env_update))
                if unsupported_mutations:
                    return Response(
                        {
                            "result": "error",
                            "code": "DATABASE_CREDENTIAL_ROTATION_UNSUPPORTED",
                            "unsupported_fields": sorted(unsupported_mutations),
                            "detail": _(
                                "This database engine does not support in-place credential or database rotation yet. "
                                "The existing database was not changed. Create a new database and migrate its data."
                            ),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                new_cfg = {**cfg, **updates, "platform": platform}
                errors = validate_db_config(platform, new_cfg)
                if errors:
                    return Response(
                        {"result": "error", "detail": "; ".join(errors)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                locked.config = new_cfg
                locked.save(update_fields=["config"])
                revision_deploy = ensure_revision_for_deploy(
                    locked,
                    force_new=True,
                )
                revision_deploy.refresh_from_db(fields=["revision", "config"])
                revision_id = str(revision_deploy.revision_id or "")
        except Exception:
            logger.exception("Failed to create an immutable DB configuration revision for deploy=%s.", deploy.pk)
            return Response(
                {"result": "error", "detail": _("Could not save the database configuration revision.")},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {
                "result": "success",
                "detail": _("Database configuration saved as a new immutable revision. Rebuild the service to apply it."),
                "revision_id": revision_id,
            },
            status=status.HTTP_200_OK,
        )

    def update(self, request, pk=None, *args, **kwargs):
        deploy = get_object_or_404(self.get_queryset(), pk=pk)
        from services.share_permissions import can_mutate_deploy
        if not can_mutate_deploy(deploy, request.user, action="can_deploy_edit"):
            return Response(
                {"error": _("You do not have permission to edit this deploy."), "code": "share_permission_denied", "action": "can_deploy_edit"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Database configuration edits are intentionally routed through
        # update_db_config above. That action creates a new immutable
        # ServiceRevision and applies engine-specific credential-rotation
        # capability checks. Generic Deploy updates cannot bypass it.
        data = _shallow_request_data(request.data)

        # A deployment belongs to its original service. Ignore service in
        # generic update requests so an edit cannot move it across services.
        if "service" in data:
            data.pop("service")

        serializer = self.get_serializer(deploy, data=data, partial=True)
        if serializer.is_valid():
            deploy = serializer.save()
            return Response(
                {"success": _("Deploy updated."), "deploy": self.get_serializer(deploy).data},
                status=status.HTTP_200_OK,
            )
        return Response(
            {"error": _("Can not update deploy."), "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def destroy(self, request, pk=None, *args, **kwargs):
        deploy = get_object_or_404(self.get_queryset(), pk=pk)
        from services.share_permissions import can_mutate_deploy
        if not can_mutate_deploy(deploy, request.user, action="can_deploy_remove"):
            return Response(
                {
                    "error": _("You do not have permission to delete this deploy."),
                    "code": "share_permission_denied",
                    "action": "can_deploy_remove",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if deploy.status in {
            DeploymentStatusChoices.PENDING,
            DeploymentStatusChoices.RUNNING,
            DeploymentStatusChoices.ROLLING_BACK,
        }:
            return Response(
                {
                    "error": _("Active deployments must be cancelled and converged before deletion."),
                    "code": "deployment_active_requires_cancel",
                },
                status=status.HTTP_409_CONFLICT,
            )
        deploy.delete()
        return Response({"success": _("Deploy deleted.")}, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="download")
    def download(self, request, pk=None):
        """Download deploy zip — owner or can_deploy_download."""
        deploy = get_object_or_404(
            self.get_queryset().select_related("service"), pk=pk
        )
        from services.share_permissions import can_mutate_deploy
        if not can_mutate_deploy(deploy, request.user, action="can_deploy_download"):
            # Owner always true via can_mutate_deploy; recipients need can_deploy_download
            return Response(
                {
                    "error": _("You do not have permission to download this deploy."),
                    "code": "share_permission_denied",
                    "action": "can_deploy_download",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if not deploy.zip_file:
            return Response(
                {"error": _("No zip file on this deploy.")},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            f = deploy.zip_file.open("rb")
        except Exception:
            return Response(
                {"error": _("Could not open zip file.")},
                status=status.HTTP_404_NOT_FOUND,
            )
        filename = Path(getattr(deploy.zip_file, "name", "") or "deploy.zip").name
        resp = FileResponse(f, as_attachment=True, filename=filename)
        return resp

    @action(detail=True, methods=["get"])
    def reveal_db_credentials(self, request, pk=None):
        """
        Return the FULL DB config including sensitive fields (password,
        root_password, username) that are masked by DeploySerializer.

        The default ``retrieve`` endpoint strips these via
        ``MaskedDBConfigField`` so they don't leak into every list/retrieve
        response.  This endpoint exists specifically for the service-detail
        UI's "Database" overview card, which needs the credentials to:
          1. Show them in the overview (so the user can copy them).
          2. Pre-fill the edit form (so the user doesn't lose the
             password by saving with an empty field).

        Security:
          * Owner-only (403 for non-owners, even superusers see only
            their own unless they're superusers).
          * Returns 400 for non-DB deploys.
          * Logs the reveal event for audit (INFO level).
        """
        deploy = get_object_or_404(
            self.get_queryset().select_related("service", "service__plan"),
            pk=pk,
        )
        denied = _require_deploy_service_action(deploy, request.user, "can_view_db_credentials")
        if denied is not None:
            return denied

        platform = _resolve_platform(deploy)
        if platform not in DB_PLATFORMS:
            return Response(
                {"result": "error", "detail": _("This deploy is not a DB platform.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cfg = _parse_deploy_config(getattr(deploy, "config", None))
        # Audit log — record that someone revealed the credentials.
        logger.info(
            "DB credentials revealed for deploy %s (platform=%s, user=%s).",
            deploy.pk, platform, request.user.pk,
        )
        return Response(
            {
                "result": "success",
                "platform": platform,
                "config": cfg,
            },
            status=status.HTTP_200_OK,
        )


@api_view(["GET"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def deploy_name_is_available(request):
    name = (request.query_params.get("name") or "").strip()
    service_id = (request.query_params.get("service_id") or "").strip() or None
    exclude_id = (
        request.query_params.get("exclude_id")
        or request.query_params.get("exclude")
        or ""
    ).strip() or None

    if len(name) < 4:
        return Response(
            {"result": False, "detail": _("The length should be at least 4.")},
            status=status.HTTP_200_OK,
        )

    qs = Deploy.objects.filter(name=name)
    if service_id:
        qs = qs.filter(service_id=service_id)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)

    if qs.exists():
        return Response(
            {"result": False, "detail": _("The name has been taken for this service.")},
            status=status.HTTP_200_OK,
        )
    return Response(
        {"result": True, "detail": _("The name is free.")},
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def deploy_logs_apiview(request, pk):
    deploy = get_object_or_404(
        Deploy.objects.select_related("service", "service__user"),
        pk=pk,
    )
    denied = _require_deploy_service_action(deploy, request.user, "can_view_deploy_logs")
    if denied is not None:
        return denied

    try:
        limit = min(max(int(request.query_params.get("limit", 10)), 1), 200)
    except ValueError:
        limit = 10

    before = request.query_params.get("before")
    after = request.query_params.get("after")

    try:
        base_qs = DeployLog.objects.using(settings.DEPLOYMENT_LOG_DB_ALIAS).filter(deploy_id=deploy.pk)

        q = (request.query_params.get("q") or "").strip()
        level_f = (request.query_params.get("level") or "").strip()
        stage_f = (request.query_params.get("stage") or "").strip()
        event_type_f = (request.query_params.get("event_type") or "").strip()
        from django.utils.dateparse import parse_datetime as _pdt
        from_ts = _pdt(request.query_params.get("from") or "") if request.query_params.get("from") else None
        to_ts = _pdt(request.query_params.get("to") or "") if request.query_params.get("to") else None

        if q:
            base_qs = base_qs.filter(message__icontains=q)
        if level_f:
            base_qs = base_qs.filter(level__iexact=level_f)
        if stage_f:
            base_qs = base_qs.filter(stage=stage_f)
        if event_type_f:
            base_qs = base_qs.filter(event_type=event_type_f)
        if from_ts:
            base_qs = base_qs.filter(created_at__gte=from_ts)
        if to_ts:
            base_qs = base_qs.filter(created_at__lte=to_ts)

        # Force a lightweight connection/table check now so the API can return
        # a stable service response instead of an uncaught DB exception.
        list(base_qs.values_list("id", flat=True)[:1])
    except Exception as exc:
        logger.warning("Deployment log database unavailable: %s", exc)
        return Response(
            {
                "result": "success",
                "deploy": DeploySerializer(deploy).data,
                "logs": [],
                "log_store_available": False,
                "detail": _("Deployment logs are temporarily unavailable."),
                "direction": "backward",
            },
            status=status.HTTP_200_OK,
        )

    if after:
        after_dt = _parse_cursor(after)
        if after_dt is None:
            return Response(
                {"result": "error", "detail": _("Invalid after timestamp.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rows = list(base_qs.filter(created_at__gt=after_dt).order_by("created_at")[:limit])
        next_after = rows[-1].created_at.isoformat() if rows else after
        return Response(
            {
                "result": "success",
                "deploy": DeploySerializer(deploy).data,
                "logs": DeployLogSerializer(rows, many=True).data,
                "next_after": next_after,
                "has_more_newer": len(rows) == limit,
                "direction": "forward",
            },
            status=status.HTTP_200_OK,
        )

    if before:
        before_dt = _parse_cursor(before)
        if before_dt is None:
            return Response(
                {"result": "error", "detail": _("Invalid before timestamp.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        queryset = base_qs.filter(created_at__lt=before_dt)
    else:
        queryset = base_qs

    rows_desc = list(queryset.order_by("-created_at")[: limit + 1])
    has_more_older = len(rows_desc) > limit
    rows_desc = rows_desc[:limit]
    rows = list(reversed(rows_desc))

    next_before = rows[0].created_at.isoformat() if rows else before
    latest_after = rows[-1].created_at.isoformat() if rows else before

    return Response(
        {
            "result": "success",
            "deploy": DeploySerializer(deploy).data,
            "logs": DeployLogSerializer(rows, many=True).data,
            "next_before": next_before,
            "latest_after": latest_after,
            "has_more_older": has_more_older,
            "direction": "backward",
        },
        status=status.HTTP_200_OK,
    )


def _extract_id(value):
    """Accept raw UUID string, int, or a dict/object with an 'id' field."""
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("id") or value.get("pk")
    if isinstance(value, str):
        value = value.strip()
        if value.startswith("{") and "'id'" in value:
            import ast
            try:
                parsed = ast.literal_eval(value)
                if isinstance(parsed, dict):
                    value = parsed.get("id") or parsed.get("pk")
            except (ValueError, SyntaxError):
                pass
        return value or None
    return value



@api_view(["GET"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def deploy_logs_export_apiview(request, pk):
    """Bounded server-side export of DeployLog rows for one deployment."""
    from django.http import StreamingHttpResponse, HttpResponse
    from django.utils.dateparse import parse_datetime as _pdt
    import json

    deploy = get_object_or_404(
        Deploy.objects.select_related("service", "service__user"),
        pk=pk,
    )
    denied = _require_deploy_service_action(deploy, request.user, "can_view_deploy_logs")
    if denied is not None:
        return denied

    EXPORT_MAX_ROWS = 5000
    try:
        limit = min(max(int(request.query_params.get("limit", EXPORT_MAX_ROWS)), 1), EXPORT_MAX_ROWS)
    except ValueError:
        limit = EXPORT_MAX_ROWS

    fmt = (request.query_params.get("format") or "txt").lower()
    if fmt not in {"txt", "jsonl"}:
        fmt = "txt"

    q = (request.query_params.get("q") or "").strip()
    level_f = (request.query_params.get("level") or "").strip()
    stage_f = (request.query_params.get("stage") or "").strip()
    event_type_f = (request.query_params.get("event_type") or "").strip()
    from_ts = _pdt(request.query_params.get("from") or "") if request.query_params.get("from") else None
    to_ts = _pdt(request.query_params.get("to") or "") if request.query_params.get("to") else None

    try:
        qs = DeployLog.objects.using(settings.DEPLOYMENT_LOG_DB_ALIAS).filter(deploy_id=deploy.pk)
        if q:
            qs = qs.filter(message__icontains=q)
        if level_f:
            qs = qs.filter(level__iexact=level_f)
        if stage_f:
            qs = qs.filter(stage=stage_f)
        if event_type_f:
            qs = qs.filter(event_type=event_type_f)
        if from_ts:
            qs = qs.filter(created_at__gte=from_ts)
        if to_ts:
            qs = qs.filter(created_at__lte=to_ts)
        rows = list(qs.order_by("created_at", "id")[:limit])
    except Exception as exc:
        logger.warning("DeployLog export DB unavailable: %s", exc)
        return Response(
            {"result": "error", "detail": _("Deployment logs are temporarily unavailable.")},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    def _line_txt(r):
        ts = r.created_at.isoformat() if getattr(r, "created_at", None) else ""
        return f"{ts} [{getattr(r, 'level', '') or ''}] [{getattr(r, 'stage', '') or ''}] {getattr(r, 'message', '') or ''}\n"

    def _line_jsonl(r):
        return json.dumps(
            {
                "id": str(getattr(r, "id", "")),
                "created_at": r.created_at.isoformat() if getattr(r, "created_at", None) else None,
                "level": getattr(r, "level", None),
                "stage": getattr(r, "stage", None),
                "event_type": getattr(r, "event_type", None),
                "message": getattr(r, "message", None),
            },
            ensure_ascii=False,
        ) + "\n"

    if fmt == "jsonl":
        body = "".join(_line_jsonl(r) for r in rows)
        ctype = "application/x-ndjson; charset=utf-8"
        filename = f"deploy-{deploy.pk}-logs.jsonl"
    else:
        body = "".join(_line_txt(r) for r in rows)
        ctype = "text/plain; charset=utf-8"
        filename = f"deploy-{deploy.pk}-logs.txt"

    resp = HttpResponse(body, content_type=ctype)
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp["X-Export-Count"] = str(len(rows))
    return resp


def _lock_service_for_user(service_id, user):
    """Lock service row if user is owner or has any active share (view)."""
    from services.api.sharing import user_can_access_service
    svc = Service.objects.select_for_update().filter(pk=service_id).first()
    if svc is None:
        raise Service.DoesNotExist
    if str(svc.user_id) == str(user.id):
        return svc
    allowed, _ = user_can_access_service(svc, user, action="can_view")
    if not allowed:
        raise Service.DoesNotExist
    return svc


def _invalidate_service_selection_cache() -> None:
    """Clear cached service projections after a deployment candidate changes.

    Service list responses are cached independently for owners, shared users,
    and admins. A selection can be made by any authorized viewer, so invalidating
    only the owner cache would leave stale candidate_deploy values in other views.
    """
    try:
        from core.app_cache import invalidate_all_services

        invalidate_all_services()
    except Exception:
        # Cache invalidation is best-effort; the database remains authoritative.
        logger.exception("Unable to invalidate service caches after deployment selection.")


@api_view(["POST"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def set_deploy_apiview(request):
    deploy_id = _extract_id(request.data.get("deploy_id"))
    service_id = _extract_id(request.data.get("service_id"))

    if not deploy_id or not service_id:
        return Response(
            {"result": "error", "detail": _("deploy_id and service_id are required.")},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        with transaction.atomic():
            service_item = _lock_service_for_user(service_id, request.user)
            deploy_item = Deploy.objects.select_related("service").get(id=deploy_id)

            if str(deploy_item.service_id) != str(service_item.id):
                return Response(
                    {
                        "result": "error",
                        "detail": _("Deploy does not belong to this service."),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Persist a UI candidate separately from selected_deploy, which is
            # only the active-revision compatibility projection. Never execute
            # or mutate runtime lifecycle state from the selection endpoint.
            is_owner = str(service_item.user_id) == str(request.user.id)
            is_staff = bool(
                getattr(request.user, "is_staff", False)
                or getattr(request.user, "is_superuser", False)
            )
            if not is_owner and not is_staff:
                from services.share_permissions import can_mutate_deploy
                if not can_mutate_deploy(deploy_item, request.user, action="can_deploy_select"):
                    return Response(
                        {
                            "result": "error",
                            "detail": _("You do not have permission to select this deploy."),
                            "code": "share_permission_denied",
                            "action": "can_deploy_select",
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

            Service.objects.filter(pk=service_item.pk).update(
                candidate_deploy_id=deploy_item.pk,
                updated_at=timezone.now(),
            )
            service_item.candidate_deploy = deploy_item

    except Service.DoesNotExist:
        return Response(
            {"result": "error", "detail": _("Service not found.")},
            status=status.HTTP_404_NOT_FOUND,
        )
    except Deploy.DoesNotExist:
        return Response(
            {"result": "error", "detail": _("Deploy not found.")},
            status=status.HTTP_404_NOT_FOUND,
        )
    except (ValueError, ValidationError) as exc:
        return Response(
            {"result": "error", "detail": str(exc) or _("Invalid deploy_id or service_id.")},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        logger.exception("set_deploy failed service=%s deploy=%s", service_id, deploy_id)
        return Response(
            {"result": "error", "detail": _("Could not select deploy."), "error": str(exc)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    _invalidate_service_selection_cache()

    return Response(
        {
            "result": "success",
            "detail": _(
                f"Deploy {deploy_item.name} selected as a candidate. "
                "Start it explicitly to deploy."
            ),
            "candidate_deploy": str(deploy_item.id),
            "selection_persisted": True,
            # Keep the legacy field semantically consistent with Service GET:
            # selected_deploy is the active revision projection, not candidate.
            "selected_deploy": (
                str(service_item.selected_deploy_id)
                if service_item.selected_deploy_id
                else None
            ),
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def unset_deploy_apiview(request):
    deploy_id = _extract_id(request.data.get("deploy_id"))
    service_id = _extract_id(request.data.get("service_id"))

    if not deploy_id or not service_id:
        return Response(
            {"result": "error", "detail": _("deploy_id and service_id are required.")},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        with transaction.atomic():
            service_item = _lock_service_for_user(service_id, request.user)
            deploy_item = Deploy.objects.select_related("service").get(id=deploy_id)

            if str(deploy_item.service_id) != str(service_item.id):
                return Response(
                    {
                        "result": "error",
                        "detail": _("Deploy does not belong to this service."),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            is_owner = str(service_item.user_id) == str(request.user.id)
            is_staff = bool(
                getattr(request.user, "is_staff", False)
                or getattr(request.user, "is_superuser", False)
            )
            if not is_owner and not is_staff:
                from services.share_permissions import can_mutate_deploy
                if not can_mutate_deploy(deploy_item, request.user, action="can_deploy_select"):
                    return Response(
                        {
                            "result": "error",
                            "detail": _("You do not have permission to unselect this deploy."),
                            "code": "share_permission_denied",
                            "action": "can_deploy_select",
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

            if service_item.candidate_deploy_id not in (None, deploy_item.pk):
                return Response(
                    {"result": "error", "detail": _("A different deployment candidate is currently selected.")},
                    status=status.HTTP_409_CONFLICT,
                )
            if service_item.candidate_deploy_id == deploy_item.pk:
                Service.objects.filter(pk=service_item.pk).update(
                    candidate_deploy_id=None,
                    updated_at=timezone.now(),
                )
                service_item.candidate_deploy = None

    except Service.DoesNotExist:
        return Response(
            {"result": "error", "detail": _("Service not found.")},
            status=status.HTTP_404_NOT_FOUND,
        )
    except Deploy.DoesNotExist:
        return Response(
            {"result": "error", "detail": _("Deploy not found.")},
            status=status.HTTP_404_NOT_FOUND,
        )
    except (ValueError, ValidationError) as exc:
        return Response(
            {"result": "error", "detail": str(exc) or _("Invalid deploy_id or service_id.")},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        logger.exception("unset_deploy failed service=%s deploy=%s", service_id, deploy_id)
        return Response(
            {"result": "error", "detail": _("Could not unselect deploy."), "error": str(exc)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    _invalidate_service_selection_cache()

    return Response(
        {
            "result": "success",
            "detail": _(
                f"Deploy {deploy_item.name} is no longer the selected candidate. "
                "The active Deployment projection was not changed."
            ),
            "candidate_deploy": None,
            "selection_persisted": True,
            "selected_deploy": (
                str(service_item.selected_deploy_id)
                if service_item.selected_deploy_id
                else None
            ),
        },
        status=status.HTTP_200_OK,
    )


# ---------------------------------------------------------------------------
# Credential generation
# ---------------------------------------------------------------------------

# Safe alphabet for DB passwords — excludes characters that break:
#   * URL / connection strings: @ : / # ? & %
#   * Shell: ' " ` \ $ ( ) ^
#   * SQL string literals: ' "
#   * JSON: " \
#   * Whitespace
# Keep only URL-and-shell-safe symbols so connection strings and copy-paste work.
_PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!.*_+-="
_DB_USERNAME_ALPHABET = string.ascii_lowercase + string.digits


def _generate_password(length: int = 24) -> str:
    """Generate a cryptographically-secure random DB password."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


def _generate_db_username(platform: str) -> str:
    """Generate a DB-safe username like 'mysql_user_a3f9k2'."""
    suffix = "".join(secrets.choice(_DB_USERNAME_ALPHABET) for _ in range(6))
    return f"{platform}_user_{suffix}"


def _generate_db_name(platform: str) -> str:
    """Generate a DB-safe database name like 'mysql_db_7hq2x9p4'."""
    suffix = "".join(secrets.choice(_DB_USERNAME_ALPHABET) for _ in range(8))
    return f"{platform}_db_{suffix}"


@api_view(["POST"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def generate_db_credentials_apiview(request):
    """
    POST /deploy/generate_db_credentials/  body: {"platform": "mysql"}
    Returns: {"username", "password", "root_password", "database", "port"}

    Generates a random, DB-safe set of credentials that the frontend can
    auto-fill into the Create Deploy form.  This endpoint exists for
    parity with the frontend's client-side generator (so the same
    generator can be reused server-side if needed, e.g. for API-only
    clients).  The frontend uses its own client-side generator by
    default — no network round-trip, secrets never leave the browser.

    The generated values follow these rules:
      * username: ``<platform>_user_<6 random lowercase+digits>`` (≤32 chars)
      * password: 24 chars from a safe alphabet (no quotes, backticks,
        dollar signs, semicolons, spaces, or URL-reserved chars)
      * root_password: same as password (only for mysql/mariadb)
      * database: ``<platform>_db_<8 random lowercase+digits>`` (≤64 chars)
      * port: null (use platform default — backend picks the standard
        port per platform)
    """
    platform = (request.data.get("platform") or "").strip().lower()
    if not platform:
        return Response(
            {"result": "error", "detail": _("'platform' field is required.")},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if platform not in DB_PLATFORMS:
        return Response(
            {
                "result": "error",
                "detail": _(
                    f"Unsupported DB platform '{platform}'. "
                    f"Supported: {', '.join(sorted(DB_PLATFORMS))}."
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    creds = {
        "username": _generate_db_username(platform),
        "password": _generate_password(24),
        "database": _generate_db_name(platform),
        "port": None,
    }
    # MySQL/MariaDB use root_password; other platforms don't.
    if platform in ("mysql", "mariadb"):
        creds["root_password"] = _generate_password(24)

    return Response(
        {"result": "success", "platform": platform, "credentials": creds},
        status=status.HTTP_200_OK,
    )


# ---------------------------------------------------------------------------
# ZIP inspection — suggest deploy config from uploaded project
# ---------------------------------------------------------------------------

@api_view(["POST"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def inspect_deploy_zip_apiview(request):
    """
    POST /deploy/inspect_zip/  (multipart: file=<zip>)
    Returns: {
        "platform": "django"|"node-express"|...,
        "framework": "django"|"express"|...,
        "server_type": "wsgi"|"asgi"|null,
        "entrypoint": "<start_command>"|null,
        "django_settings_module": "myproject.settings"|null,
        "static_dir": "/app/static"|null,
        "media_dir": "/app/media"|null,
        "suggested_config": { ... },  # ready-to-paste JSON for the config field
        "markers": ["manage.py", "requirements.txt", ...],  # detected marker files
        "raw": { ... },  # the full platform inspection result, for debugging
    }

    Reuses the existing ``extract_zip_to_temp`` + ``enrich_config_from_project``
    infrastructure from ``deployments.core.platform_bridge``.  The endpoint
    is read-only — it does NOT create a Deploy, just inspects the zip and
    returns a suggested config that the user can review and edit before
    submitting the actual create form.

    Security:
      * Reuses the same zip-safety checks as the deploy endpoint (Zip-Slip
        protection, size caps, symlink rejection) via ``extract_zip_to_temp``.
      * Temp files are cleaned up in a ``finally`` block.
      * No authentication beyond ``IsAuthenticated`` — any logged-in user
        can inspect any zip they upload.  The zip is never persisted.
    """
    uploaded = request.FILES.get("file")
    if not uploaded:
        return Response(
            {"result": "error", "detail": _("'file' field is required (multipart upload).")},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Reject obviously non-zip uploads early — the extraction code would
    # catch this too, but a clean 400 is friendlier than a 500.
    if not (uploaded.name or "").lower().endswith(".zip"):
        return Response(
            {"result": "error", "detail": _("File must be a .zip archive.")},
            status=status.HTTP_400_BAD_REQUEST,
        )

    max_bytes = int(getattr(settings, "DEPLOY_MAX_ZIP_BYTES", 100 * 1024 * 1024))
    if getattr(uploaded, "size", None) is not None and uploaded.size > max_bytes:
        return Response(
            {"result": "error", "detail": _("ZIP file exceeds the deployment upload limit.")},
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )

    # Save to a temp file — extract_zip_to_temp takes a path, not a file.
    tmp_zip_path = None
    tmp_dir = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".zip", delete=False, prefix="deploy-inspect-"
        ) as tmp:
            total = 0
            for chunk in uploaded.chunks():
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("ZIP file exceeds the deployment upload limit.")
                tmp.write(chunk)
            tmp_zip_path = tmp.name

        # Import here so the import-failure doesn't break the whole module
        # if the deployments package is in a weird state.
        try:
            from deployments.core.platform_bridge import (
                extract_zip_to_temp,
                enrich_config_from_project,
            )
            from deployments.core.types import DeploymentConfig
            from deployments.core.platforms.registry import PlatformRegistry
        except ImportError as exc:
            logger.exception("Failed to import platform inspection modules: %s", exc)
            return Response(
                {
                    "result": "error",
                    "detail": _(
                        "Platform inspection is not available on this server. "
                        "Please write the config JSON manually."
                    ),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            tmp_dir, project_root = extract_zip_to_temp(tmp_zip_path)
        except (ValueError, FileNotFoundError) as exc:
            return Response(
                {"result": "error", "detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # enrich_config_from_project only fills EMPTY fields. platform MUST
        # be empty — otherwise detection never overwrites hard-coded "docker".
        try:
            config = DeploymentConfig(
                name="inspect",
                tag="inspect",
                zip_path=tmp_zip_path,
                dockerfile_template="",
                max_cpu=plan_cpu_f if plan_cpu_f is not None else 1.0,
                max_ram=int(plan_ram_f) if plan_ram_f is not None else 512,
                networks=[],
                volumes=[],
                port=None,
                read_only=False,
                platform="",
                platform_type="app",
            )
        except TypeError:
            try:
                config = DeploymentConfig(
                    name="inspect",
                    tag="inspect",
                    zip_path=tmp_zip_path,
                    dockerfile_template="",
                    max_cpu=1.0,
                    max_ram=512,
                    networks=[],
                    volumes=[],
                    port=None,
                    read_only=False,
                    platform=None,
                    platform_type="app",
                )
            except TypeError:
                try:
                    config = DeploymentConfig(
                        name="inspect",
                        tag="inspect",
                        zip_path=tmp_zip_path,
                        dockerfile_template="",
                        max_cpu=1.0,
                        max_ram=512,
                        networks=[],
                        volumes=[],
                        port=None,
                        read_only=False,
                        platform_type="app",
                    )
                except TypeError:
                    config = None

        _PYTHON_FAMILY = {"django", "flask", "python", "fastapi"}

        detection_raw = {}
        suggested_config: dict = {}
        markers: list[str] = []
        if config is not None:
            try:
                enriched = enrich_config_from_project(config, project_root)
                detected_platform = (
                    str(getattr(enriched, "platform", None) or "").strip().lower()
                )
                suggested_config = {
                    "platform": detected_platform or "docker",
                }

                is_python_family = detected_platform in _PYTHON_FAMILY
                if is_python_family and detected_platform == "fastapi":
                    enriched_extra = getattr(enriched, "extra", None) or {}
                    fastapi_profile = (
                        enriched_extra.get("fastapi_profile")
                        if isinstance(enriched_extra, dict)
                        else None
                    )
                    fastapi_profile = dict(fastapi_profile or {})
                    if fastapi_profile:
                        suggested_config["fastapi"] = {
                            "entrypoint": fastapi_profile.get("entrypoint"),
                            "app_dir": (
                                str(fastapi_profile.get("runtime_working_directory") or "")
                                .replace("/app/", "", 1)
                                .strip("/")
                                or None
                            ),
                        }
                        if fastapi_profile.get("healthcheck_path"):
                            suggested_config["healthcheck_path"] = fastapi_profile["healthcheck_path"]
                else:
                    if getattr(enriched, "entry_point", None):
                        suggested_config["entry_point"] = enriched.entry_point
                    if getattr(enriched, "start_command", None):
                        suggested_config["start_command"] = enriched.start_command
                if is_python_family:
                    # Surface the detector's non-secret runtime settings so
                    # the frontend can present a complete, reviewable FastAPI
                    # configuration instead of only showing platform/entrypoint.
                    for source_key, target_key in (
                        ("runtime_version", "python_version"),
                        ("install_command", "install_command"),
                        ("package_manager", "package_manager"),
                        ("working_directory", "working_directory"),
                        ("port", "port"),
                    ):
                        value = getattr(enriched, source_key, None)
                        if value not in (None, ""):
                            suggested_config[target_key] = value


                # server_type / celery / worker_count only for Python-family apps.
                # Never surface them for PHP, Node, static, Go, etc.
                if is_python_family:
                    if getattr(enriched, "server_type", None):
                        suggested_config["server_type"] = enriched.server_type
                    suggested_config["celery"] = bool(
                        getattr(enriched, "celery", False)
                    )
                    suggested_config["celery_beat"] = bool(
                        getattr(enriched, "celery_beat", False)
                    )

                    try:
                        from deployments.common.config import (
                            suggest_worker_count,
                            parse_workers_from_command,
                            apply_workers_to_command,
                        )
                    except ImportError:
                        suggest_worker_count = None
                        parse_workers_from_command = None
                        apply_workers_to_command = None

                    ep = suggested_config.get("entry_point")
                    from_cmd = (
                        parse_workers_from_command(ep)
                        if parse_workers_from_command
                        else None
                    )
                    if suggest_worker_count and (
                        plan_cpu_f is not None or plan_ram_f is not None
                    ):
                        wc = suggest_worker_count(
                            plan_cpu_f,
                            plan_ram_f,
                            platform=suggested_config.get("platform"),
                            default=1,
                        )
                    elif from_cmd:
                        wc = from_cmd
                    else:
                        wc = int(getattr(enriched, "worker_count", None) or 1) or 1

                    suggested_config["worker_count"] = max(1, int(wc))
                    if ep and apply_workers_to_command:
                        suggested_config["entry_point"] = apply_workers_to_command(
                            ep, suggested_config["worker_count"]
                        )

                try:
                    from deployments.core.platform_bridge import get_project_cfg
                    project_cfg = get_project_cfg(enriched)
                    if project_cfg is not None:
                        detection_raw = {
                            k: v for k, v in vars(project_cfg).items()
                            if not k.startswith("_") and _json_safe(v)
                        }
                        markers = list(getattr(project_cfg, "markers", []) or [])
                        raw_plat = (
                            str(
                                detection_raw.get("platform")
                                or detection_raw.get("framework")
                                or ""
                            )
                            .strip()
                            .lower()
                        )
                        if raw_plat and (
                            not detected_platform or detected_platform == "docker"
                        ):
                            suggested_config["platform"] = raw_plat
                            detected_platform = raw_plat
                            # Re-evaluate python-family after platform correction
                            if (
                                detected_platform in _PYTHON_FAMILY
                                and "celery" not in suggested_config
                            ):
                                suggested_config["celery"] = False
                                suggested_config["celery_beat"] = False
                                suggested_config["worker_count"] = 1
                except Exception:
                    pass
            except Exception as exc:
                logger.warning(
                    "enrich_config_from_project failed during zip inspection: %s",
                    exc, exc_info=True,
                )

        if not markers:
            try:
                from deployments.core.platforms.inspector import ProjectInspector
                inspector = ProjectInspector(project_root)
                if hasattr(inspector, "markers") and isinstance(inspector.markers, list):
                    markers = sorted(inspector.markers)
                elif hasattr(inspector, "scan"):
                    inspector.scan()
                    markers = sorted(getattr(inspector, "markers", []) or [])
            except Exception:
                markers = []

        # Marker heuristic if platform still docker/empty.
        current_plat = str(suggested_config.get("platform") or "").strip().lower()
        if (not current_plat or current_plat == "docker") and markers:
            marker_set = {str(m).lower().replace("\\", "/") for m in markers}
            basename_set = {m.split("/")[-1] for m in marker_set}
            if "manage.py" in basename_set or any(
                m.endswith("/settings.py") or m == "settings.py" for m in marker_set
            ):
                suggested_config["platform"] = "django"
                detection_raw.setdefault("framework", "django")
            elif "package.json" in basename_set:
                suggested_config["platform"] = "node"
                detection_raw.setdefault("framework", "node")
            elif any(
                m in basename_set for m in ("app.py", "wsgi.py", "asgi.py")
            ) and (
                "requirements.txt" in basename_set or "pyproject.toml" in basename_set
            ):
                suggested_config["platform"] = "flask"
                detection_raw.setdefault("framework", "flask")
            elif any(m.endswith(".php") for m in marker_set) or "composer.json" in basename_set:
                suggested_config["platform"] = "php"
                detection_raw.setdefault("framework", "php")

        # Final strip: if platform is not Python-family, drop celery keys.
        final_plat = str(suggested_config.get("platform") or "").strip().lower()
        if final_plat not in _PYTHON_FAMILY:
            suggested_config.pop("celery", None)
            suggested_config.pop("celery_beat", None)
            suggested_config.pop("worker_count", None)
            suggested_config.pop("server_type", None)

        return Response(
            {
                "result": "success",
                "platform": suggested_config.get("platform"),
                "framework": detection_raw.get("framework"),
                "server_type": suggested_config.get("server_type"),
                "entrypoint": suggested_config.get("entry_point"),
                "start_command": suggested_config.get("start_command"),
                "fastapi_profile": (
                    (getattr(enriched, "extra", None) or {}).get("fastapi_profile")
                    if "enriched" in locals() and isinstance(getattr(enriched, "extra", None), dict)
                    else None
                ),
                "django_settings_module": detection_raw.get("django_settings_module"),
                "static_dir": detection_raw.get("static_dir"),
                "media_dir": detection_raw.get("media_dir"),
                "suggested_config": suggested_config,
                "markers": markers,
                "raw": detection_raw,
                "worker_count": suggested_config.get("worker_count"),
                "plan_cpu": plan_cpu_f,
                "plan_ram": plan_ram_f,
            },
            status=status.HTTP_200_OK,
        )

    finally:
        # Cleanup — never leave temp files behind.
        if tmp_dir and os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        if tmp_zip_path and os.path.exists(tmp_zip_path):
            try:
                os.unlink(tmp_zip_path)
            except OSError:
                pass


def _json_safe(value) -> bool:
    """Return True if ``value`` is JSON-serializable (for the inspect endpoint)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, (list, tuple)):
        return all(_json_safe(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _json_safe(v) for k, v in value.items())
    return False


@api_view(["GET", "POST"])
@authentication_classes([JWTAuthentication])
@permission_classes([IsAuthenticated])
def deploy_config_contract_apiview(request):
    """GET/POST /deploy/config_contract/

    Returns the documented contract for ``Deploy.config`` so users know
    which keys they can put in the JSON ``config`` field and what each one
    does. POST lets the caller submit a draft config and get a validation
    report (warnings + suggested corrections) without creating a Deploy.

    GET response:
        {
            "result": "success",
            "contract": { "<key>": { "type": "...", "description": "..." }, ... },
            "blocked_keys": ["resource_limits", "worker_count", ...],
            "platforms": ["laravel", "php", "django", ...],
            "mirrors": {
                "npm":     "https://registry.npmjs.org",
                "composer":"https://package-mirror.liara.ir/...",
                "docker":  "docker.arvancloud.ir",
                "python":  "https://mirror-pypi.runflare.com/simple"
            },
            "example": { "platform": "laravel", "env": { "APP_ENV": "production" } }
        }

    POST (body = the draft config):
        {
            "result": "success",
            "warnings": [...],
            "unknown_keys": [...],
            "known_keys": [...],
            "blocked_stripped": [...],
            "sanitized": { ... }     # the config after stripping blocked keys
        }
    """
    from deployments.common.config import (
        TENANT_CONFIG_KEYS,
        TENANT_BLOCKED_KEYS,
        validate_tenant_config,
        sanitize_tenant_config,
        parse_config,
    )
    from core.global_settings.config import PLATFORM_CHOICES

    # Read operator-configured mirrors (these are not secrets — they are
    # documented in the SystemSetting table and shown in the admin UI).
    mirrors: dict[str, str] = {}
    try:
        from core import settings_service as svc
        mirrors = {
            "docker": svc.mirror_docker(),
            "python": svc.mirror_python(),
            "npm": svc.mirror_npm(),
            "composer": svc.mirror_composer(),
            "apt": svc.mirror_apt(),
            "go": svc.mirror_go(),
        }
    except Exception:
        # Settings service not available (e.g. during migrations). Fall
        # back to the code-level constants.
        try:
            from core.global_settings import config as _gcfg
            mirrors = {
                "docker": getattr(_gcfg, "MIRROR_DOCKER", "docker.io"),
                "python": getattr(_gcfg, "MIRROR_PYTHON", "https://pypi.org/simple"),
                "npm": "https://registry.npmjs.org",
                "composer": getattr(_gcfg, "MIRROR_COMPOSER", ""),
                "apt": "",
                "go": "",
            }
        except Exception:
            mirrors = {}

    platforms = sorted({value for value, _label in PLATFORM_CHOICES})

    if request.method == "POST":
        body = request.data if request.data is not None else {}
        report = validate_tenant_config(body)
        sanitized = sanitize_tenant_config(parse_config(body))
        return Response(
            {
                "result": "success",
                "warnings": report.get("warnings", []),
                "unknown_keys": report.get("unknown_keys", []),
                "known_keys": report.get("known_keys", []),
                "blocked_stripped": report.get("blocked_stripped", []),
                "sanitized": sanitized,
                "contract": {k: v for k, v in TENANT_CONFIG_KEYS.items()},
                "blocked_keys": sorted(TENANT_BLOCKED_KEYS),
            },
            status=status.HTTP_200_OK,
        )

    return Response(
        {
            "result": "success",
            "contract": {k: v for k, v in TENANT_CONFIG_KEYS.items()},
            "blocked_keys": sorted(TENANT_BLOCKED_KEYS),
            "platforms": platforms,
            "mirrors": mirrors,
            "example": {
                "platform": "laravel",
                "env": {"APP_ENV": "production", "APP_DEBUG": "false"},
                "frontend": {
                    "npm_registry": mirrors.get("npm") or "https://registry.npmjs.org",
                    "package_manager": "npm",
                },
            },
        },
        status=status.HTTP_200_OK,
    )
