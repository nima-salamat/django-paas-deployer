from .models import Plan
from .serializers import PlanSerializer, UnauthorizedPlanSerializer
from rest_framework.viewsets import ViewSet
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated, BasePermission, AllowAny
from auth_users.authentication import SessionJWTAuthentication as JWTAuthentication
from core.global_settings import config
from core.utils import is_valid_uuid4
from django.utils.translation import gettext as _
from django.db.models import Q
from django.db import transaction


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
    if getattr(user, "is_superuser", False):
        return True
    return code in _user_rules(user)


class HasPlansViewRule(BasePermission):
    def has_permission(self, request, view):
        u = request.user
        if not u or not u.is_authenticated:
            return False
        if u.is_superuser:
            return True
        if not u.is_staff:
            return False
        return _user_has_rule(u, "plans.view") or _user_has_rule(u, "plans.manage")


class HasPlansManageRule(BasePermission):
    def has_permission(self, request, view):
        u = request.user
        if not u or not u.is_authenticated:
            return False
        if u.is_superuser:
            return True
        if not u.is_staff:
            return False
        return _user_has_rule(u, "plans.manage")


class PlanAdminPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class PlanAdminViewSet(ViewSet):
    """
    Admin CRUD for plans.

    GET list/retrieve  → plans.view (or manage)
    POST/PUT/PATCH/DELETE → plans.manage
    Superuser bypasses all checks.
    """
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    pagination_class = PlanAdminPagination

    def get_permissions(self):
        if self.action in ("create", "update", "destroy"):
            return [IsAuthenticated(), HasPlansManageRule()]
        return [IsAuthenticated(), HasPlansViewRule()]

    def get_authenticators(self):
        return [auth() for auth in self.authentication_classes]

    def list(self, request):
        from core.app_cache import cache_get, cache_set, plan_admin_list_key, get_cache_ttl
        params = {k: (request.query_params.get(k) or "") for k in ("q", "q_search", "platform", "plan_type", "page", "page_size")}
        key = plan_admin_list_key(params)
        cached = cache_get(key)
        if cached is not None:
            return Response(cached)
        qs = Plan.objects.all().order_by("name", "platform")
        q = (params.get("q") or params.get("q_search") or "").strip()
        platform = (params.get("platform") or "").strip()
        plan_type = (params.get("plan_type") or "").strip()
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(platform__icontains=q))
        if platform:
            qs = qs.filter(platform=platform)
        if plan_type:
            qs = qs.filter(plan_type=plan_type)
        paginator = PlanAdminPagination()
        page = paginator.paginate_queryset(qs, request)
        serializer = PlanSerializer(page, many=True)
        resp = paginator.get_paginated_response(serializer.data)
        cache_set(key, resp.data, get_cache_ttl("plan"))
        return resp

    def retrieve(self, request, pk=None):
        try:
            plan = Plan.objects.get(pk=pk)
        except Plan.DoesNotExist:
            return Response({"error": _("Not found.")}, status=status.HTTP_404_NOT_FOUND)
        serializer = PlanSerializer(plan)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def create(self, request):
        serializer = PlanSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            try:
                from core.app_cache import invalidate_all_plans
                invalidate_all_plans()
            except Exception:
                pass
            return Response(
                {"success": True, "message": _("Plan created."), "data": serializer.data},
                status=status.HTTP_201_CREATED,
            )
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def update(self, request, pk=None):
        try:
            plan = Plan.objects.get(pk=pk)
        except Plan.DoesNotExist:
            return Response({"error": _("Not found.")}, status=status.HTTP_404_NOT_FOUND)
        serializer = PlanSerializer(plan, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            try:
                from core.app_cache import invalidate_all_plans
                invalidate_all_plans()
            except Exception:
                pass
            return Response(
                {"success": True, "message": _("Plan updated."), "data": serializer.data}
            )
        return Response(
            {"success": False, "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def destroy(self, request, pk=None):
        from django.db import transaction
        from services.models import Service

        try:
            with transaction.atomic():
                # Lock the referenced plan while checking assignments. This
                # prevents a concurrent service from attaching it between the
                # existence check and deletion.
                plan = Plan.objects.select_for_update().get(pk=pk)
                if Service.objects.filter(plan=plan).exists():
                    return Response(
                        {
                            "success": False,
                            "message": _("Cannot delete: plan is still assigned to one or more services."),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                plan.delete()
        except Plan.DoesNotExist:
            return Response({"error": _("Not found.")}, status=status.HTTP_404_NOT_FOUND)

        try:
            from core.app_cache import invalidate_all_plans
            invalidate_all_plans()
        except Exception:
            pass
        return Response(
            {"success": True, "message": _("Plan deleted.")},
            status=status.HTTP_200_OK,
        )


class PlatformPlansAPIView(APIView):
    # Public catalog endpoint: make the anonymous policy explicit and do not
    # attempt to parse an invalid bearer token before the AllowAny check.
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(data=config.PLATFORM_CHOICES, status=status.HTTP_200_OK)

    def post(self, request):
        data = request.data
        platform = data.get("platform")
        query_argument = ""
        if platform:
            for i,j in config.PLATFORM_CHOICES:
                if platform in (i,j):
                    query_argument = i
                    
        if not query_argument:
            return Response(data={"error":_("Incorrect platform.")}, status=status.HTTP_400_BAD_REQUEST)
            
        plans = Plan.objects.filter(platform=query_argument)
        if not plans.exists():
            return Response(data={"error":_("There is not such plans.")}, status=status.HTTP_404_NOT_FOUND)
        
        serializer = PlanSerializer(plans, many=True)
        
        return Response(data=serializer.data, status=status.HTTP_200_OK)

class PlansApiView(APIView):
    # Public customer-facing plan catalog. Keep this explicitly anonymous so
    # the endpoint cannot accidentally inherit a future global permission.
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        """
        GET /plans/ 
        GET /plans/?id=1,2,3 
        GET /plans/?id=1   
        """
        from core.app_cache import cache_get, cache_set, plan_list_key, plan_detail_key, get_cache_ttl
        ids = request.query_params.get("id", "")
        if not ids:
            key = plan_list_key({"page": request.query_params.get("page") or "1"})
            cached = cache_get(key)
            if cached is not None:
                return Response(cached)
            plans = Plan.objects.all().order_by("platform")
        else:
            if "," in ids:
                all_ids = [i for i in ids.split(",") if i and is_valid_uuid4(i)]
                        
                plans = Plan.objects.filter(pk__in=all_ids).order_by("platform")
                if not plans.exists():
                    return Response(data={"error": _("Plan not found.")}, status=status.HTTP_404_NOT_FOUND)

            else:
                if not is_valid_uuid4(ids):
                    return Response(
                        data={
                            "error": _("Invalid UUID format."),
                            "details": _("Please provide a valid UUID v4 format."),
                            "received_id": ids
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )
                try:
                    plan = Plan.objects.get(pk=ids)
                except Plan.DoesNotExist:
                    return Response(data={_("error"): _("Plan not found.")}, status=status.HTTP_404_NOT_FOUND)
        
                serializer = PlanSerializer(plan)
                return Response(data=serializer.data, status=status.HTTP_200_OK)
                

        paginator = PageNumberPagination()
        paginated_plans = paginator.paginate_queryset(plans, request)
        serializer = PlanSerializer(paginated_plans, many=True)
        resp = paginator.get_paginated_response(serializer.data)
        try:
            from core.app_cache import cache_set, plan_list_key, get_cache_ttl
            cache_set(plan_list_key({"page": request.query_params.get("page") or "1"}), resp.data, get_cache_ttl("plan"))
        except Exception:
            pass
        return resp


class PlanApplyAPIView(APIView):
    """
    POST /plans/<planId>/apply
    Body: { "target_type": "service", "target_id": "<uuid>", "applyImmediately": true }
    """
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, planId=None):
        from uuid import uuid4

        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.db import transaction
        from django.utils import timezone

        from core.global_settings.config import SERVICE_STATUS_CHOICES
        from deploy.api_config import (
            _db_credential_audit,
            _normalize_db_credentials,
            _parse_deploy_config,
        )
        from deploy.models import Deploy, DeploymentStatusChoices
        from deployments.celery.tasks import deploy as start_service, run_db_deploy
        from deployments.common.exceptions import InvalidServiceStateError
        from deployments.core.db_deployer import DB_PLATFORMS, validate_db_config
        from deployments.core.state.manager import StateManager
        from services.billing import service_has_start_credit
        from services.lifecycle import bump_lifecycle
        from services.lifecycle.fencing import StaleLifecycleError
        from services.models import Service
        from services.revisioning import get_active_deploy

        try:
            plan = Plan.objects.get(pk=planId)
        except (Plan.DoesNotExist, DjangoValidationError, ValueError, TypeError):
            return Response({"error": _('Plan not found.')}, status=status.HTTP_404_NOT_FOUND)

        data = request.data or {}
        target_type = data.get('target_type')
        target_id = data.get('target_id')
        if target_type != 'service' or not target_id:
            return Response({"error": _('Invalid target_type or missing target_id.')}, status=status.HTTP_400_BAD_REQUEST)

        raw_apply_immediately = data.get("applyImmediately", False)
        if isinstance(raw_apply_immediately, bool):
            apply_immediately = raw_apply_immediately
        elif isinstance(raw_apply_immediately, int) and raw_apply_immediately in (0, 1):
            apply_immediately = bool(raw_apply_immediately)
        elif isinstance(raw_apply_immediately, str) and raw_apply_immediately.strip().lower() in {"true", "false"}:
            apply_immediately = raw_apply_immediately.strip().lower() == "true"
        else:
            return Response(
                {"error": _('applyImmediately must be a boolean.')},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                service = (
                    Service.objects.select_for_update()
                    .select_related("plan")
                    .get(pk=target_id, user=request.user)
                )

                # ApplicationInstance owns every child Service's plan/network
                # contract. Direct plan mutation would bypass aggregate orchestration.
                if service.source_kind == Service.SourceKind.CATALOG:
                    return Response(
                        {
                            "result": "error",
                            "code": "catalog_service_plan_managed",
                            "detail": _('This service plan is managed by its Ready App installation.'),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                current_plan = service.plan
                if (
                    current_plan.platform != plan.platform
                    or current_plan.plan_type != plan.plan_type
                ):
                    return Response(
                        {
                            "result": "error",
                            "code": "incompatible_plan",
                            "detail": _('A service can only use a plan with the same platform and plan type.'),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                transitional = {
                    SERVICE_STATUS_CHOICES.QUEUED,
                    SERVICE_STATUS_CHOICES.DEPLOYING,
                    SERVICE_STATUS_CHOICES.STOPPING,
                }
                if service.status in transitional:
                    return Response(
                        {
                            "result": "error",
                            "code": "service_transition_in_progress",
                            "detail": _('Plan changes are unavailable while the service is transitioning.'),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                # All checks run before the plan is durably changed. A return
                # from inside atomic() commits, so do not mutate until the whole
                # immediate-redeploy request has passed validation.
                deploy_item = None
                platform = str(plan.platform or "").strip().lower()
                is_db = platform in DB_PLATFORMS
                deploy_config = None
                if apply_immediately:
                    deploy_item = get_active_deploy(service, for_update=True)
                    if deploy_item is None or service.active_revision_id is None:
                        return Response(
                            {
                                "result": "error",
                                "code": "service_revision_missing",
                                "detail": _('Service has no active revision to apply.'),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    deploy_item = (
                        Deploy.objects.select_for_update()
                        .select_related("service", "service__plan")
                        .get(pk=deploy_item.pk)
                    )
                    if deploy_item.status in (
                        DeploymentStatusChoices.RUNNING,
                        DeploymentStatusChoices.ROLLING_BACK,
                    ) or (
                        deploy_item.status == DeploymentStatusChoices.PENDING
                        and bool(deploy_item.execution_task_id)
                    ):
                        return Response(
                            {
                                "result": "error",
                                "code": "deployment_already_running",
                                "detail": _('The active deployment already has an execution in progress.'),
                            },
                            status=status.HTTP_409_CONFLICT,
                        )

                    # The selected plan may have a different hourly price.
                    # Check credit against the target plan, not the old one.
                    service.plan = plan
                    if not service_has_start_credit(service):
                        return Response(
                            {
                                "result": "error",
                                "code": "INSUFFICIENT_BALANCE",
                                "detail": _('Your available credit is exhausted. Add credit before starting this paid service.'),
                            },
                            status=status.HTTP_402_PAYMENT_REQUIRED,
                        )

                    deploy_config = _parse_deploy_config(deploy_item.config)
                    deploy_config["platform"] = platform
                    if is_db:
                        deploy_config = _normalize_db_credentials(deploy_config, platform)
                        errors = validate_db_config(platform, deploy_config)
                        audit = _db_credential_audit(deploy_config)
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
                            str(deploy_config.get("root_password") or "").strip()
                            or str(deploy_config.get("password") or "").strip()
                        ):
                            return Response(
                                {
                                    "result": "error",
                                    "detail": _(
                                        "MySQL/MariaDB deploy.config has no root_password/password. "
                                        "Update credentials before starting."
                                    ),
                                    "credential_audit": audit,
                                },
                                status=status.HTTP_400_BAD_REQUEST,
                            )

                # Persist the requested plan through model validation.
                service.plan = plan
                service.save(update_fields=["plan"])

                if apply_immediately:
                    # The Celery worker accepts a deployment only when both
                    # Deploy.execution_task_id and Service.task_id match its
                    # task ID, and it fences completion by lifecycle generation.
                    # Merely setting status=QUEUED and calling delay() leaves an
                    # unowned job that the worker correctly refuses to execute.
                    task_id = str(uuid4())
                    previous_active = get_active_deploy(service, for_update=True)
                    previous_deploy_id = previous_active.pk if previous_active else None
                    if previous_deploy_id == deploy_item.pk:
                        previous_deploy_id = None

                    lifecycle_generation = bump_lifecycle(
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
                            "lifecycle_generation": lifecycle_generation,
                        },
                        expected_lifecycle_generation=lifecycle_generation,
                    )
                    deploy_updates = {
                        "stage": "queued",
                        "progress": 0,
                        "status_message": _("Deployment queued."),
                        "error_message": "",
                        "cancel_requested": False,
                        "execution_task_id": task_id,
                        "worker_heartbeat_at": None,
                        "previous_deploy_id": previous_deploy_id,
                        "expected_lifecycle_generation": lifecycle_generation,
                        "expected_active_revision_id": str(service.active_revision_id or ""),
                        "worker_recovery_attempts": 0,
                    }
                    if deploy_config is not None and deploy_config != _parse_deploy_config(deploy_item.config):
                        deploy_updates["config"] = deploy_config
                    StateManager.transition_deploy(
                        deploy_item.pk,
                        DeploymentStatusChoices.PENDING,
                        update_fields=deploy_updates,
                    )

                    deploy_pk = str(deploy_item.pk)
                    if is_db:
                        transaction.on_commit(
                            lambda deploy_id=deploy_pk, tid=task_id: run_db_deploy.apply_async(
                                args=[deploy_id],
                                task_id=tid,
                            )
                        )
                    else:
                        transaction.on_commit(
                            lambda deploy_id=deploy_pk, tid=task_id: start_service.apply_async(
                                args=[deploy_id],
                                task_id=tid,
                            )
                        )

        except Service.DoesNotExist:
            return Response({"error": _('Service not found.')}, status=status.HTTP_404_NOT_FOUND)
        except Deploy.DoesNotExist:
            return Response(
                {
                    "result": "error",
                    "code": "service_revision_missing",
                    "detail": _('The active deployment no longer exists.'),
                },
                status=status.HTTP_409_CONFLICT,
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return Response(
                {"error": _('The requested plan change is invalid.'), "detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except (InvalidServiceStateError, StaleLifecycleError) as exc:
            return Response(
                {
                    "result": "error",
                    "code": "service_transition_conflict",
                    "detail": str(exc),
                },
                status=status.HTTP_409_CONFLICT,
            )

        response_data = {
            "result": "success",
            "detail": _('Plan applied to target.'),
        }
        if apply_immediately and deploy_item is not None:
            response_data["task_id"] = task_id
        return Response(response_data, status=status.HTTP_202_ACCEPTED)
