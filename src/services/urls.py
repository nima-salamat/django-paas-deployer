from logs.admin_api import logging_health_apiview
from logs.ingest_api import runtime_logs_ingest_apiview
from django.urls import path
from rest_framework.routers import DefaultRouter

from .api.shell import shell_info_apiview, shell_catalog_apiview, shell_create_apiview, shell_replace_apiview, shell_command_apiview, shell_close_apiview, shell_file_apiview, shell_download_apiview, shell_tree_apiview, shell_tree_meta_apiview, shell_audit_apiview, shell_audit_export_apiview, shell_history_apiview, shell_env_apiview, shell_health_apiview

from services.api.runtime import service_logs_apiview, service_logs_export_apiview
from services.api.billing_usage import BillingUsageAPIView
from services.api.configuration import (
    ServiceConfigurationAPIView,
    ServiceEnvironmentAPIView,
    ServiceSecretsAPIView,
    ServiceEndpointAPIView,
    ServiceNetworksAPIView,
    ServiceDatabaseBindingsAPIView,
    DatabaseResourceAPIView,
    ServiceRevisionAPIView,
    ServiceRevisionDetailAPIView,
    ServiceRevisionRollbackAPIView,
)
from services.apis import (
    ServiceViewSet,
    PrivateNetworkViewSet,
    VolumeViewSet,
    AdminServiceViewSet,
    AdminPrivateNetworkViewSet,
    AdminVolumeViewSet,
    start_service_apiview,
    stop_service_apiview,
    force_cancel_deploy_apiview,
    service_status_apiview,
    restart_service_apiview,
    volume_files_apiview,
    volume_download_apiview,
    purge_service_runtime_apiview,
    admin_start_service_apiview,
    admin_stop_service_apiview,
    admin_purge_service_runtime_apiview,
    # Sharing
    list_my_services,
    list_shared_services,
    list_services_unified,
    create_share,
    share_detail,
    share_permissions,
    share_events,
    shares_for_group,
    leave_share,
    share_presets,
    share_members,
    service_access_info,
    service_volume_capabilities_apiview,
)

# ---------------------------------------------------------------------------
# User-facing routes — ALWAYS scoped to request.user (even for staff)
# ---------------------------------------------------------------------------
router = DefaultRouter()
router.register(r"service", ServiceViewSet, basename="service")
router.register(r"networks", PrivateNetworkViewSet, basename="private-network")
router.register(r"volume", VolumeViewSet, basename="volume")

# ---------------------------------------------------------------------------
# Admin panel routes — require services.view / services.manage rules
# ---------------------------------------------------------------------------
admin_router = DefaultRouter()
admin_router.register(r"admin/services", AdminServiceViewSet, basename="admin-service")
admin_router.register(r"admin/networks", AdminPrivateNetworkViewSet, basename="admin-network")
admin_router.register(r"admin/volumes", AdminVolumeViewSet, basename="admin-volume")

urlpatterns = (
    router.urls
    + admin_router.urls
    + [
        path("billing/usage/", BillingUsageAPIView.as_view(), name="billing_usage"),
        path("start_service/", start_service_apiview, name="start_service"),
        path("stop_service/", stop_service_apiview, name="stop_service"),
        path("restart_service/", restart_service_apiview, name="restart_service"),
        path("force_cancel_deploy/", force_cancel_deploy_apiview, name="force_cancel_deploy"),
        path("purge_service_runtime/", purge_service_runtime_apiview, name="purge_service_runtime"),
        # Admin cross-user runtime actions
        path("admin/start_service/", admin_start_service_apiview, name="admin_start_service"),
        path("admin/stop_service/", admin_stop_service_apiview, name="admin_stop_service"),
        path("admin/purge_service_runtime/", admin_purge_service_runtime_apiview, name="admin_purge_service_runtime"),
        path("service_status/", service_status_apiview, name="service_status"),
        path("service/<uuid:service_id>/volume-capabilities/", service_volume_capabilities_apiview, name="service_volume_capabilities"),
        path("service/<uuid:service_id>/configuration/", ServiceConfigurationAPIView.as_view(), name="service_configuration"),
        path("service/<uuid:service_id>/environment/", ServiceEnvironmentAPIView.as_view(), name="service_environment"),
        path("service/<uuid:service_id>/secrets/", ServiceSecretsAPIView.as_view(), name="service_secrets"),
        path("service/<uuid:service_id>/endpoints/", ServiceEndpointAPIView.as_view(), name="service_endpoints"),
        path("service/<uuid:service_id>/networks/", ServiceNetworksAPIView.as_view(), name="service_networks"),
        path("service/<uuid:service_id>/databases/", ServiceDatabaseBindingsAPIView.as_view(), name="service_database_bindings"),
        path("service/<uuid:service_id>/database-resources/", DatabaseResourceAPIView.as_view(), name="service_database_resources"),
        path("service/<uuid:service_id>/revisions/", ServiceRevisionAPIView.as_view(), name="service_revisions"),
        path("service/<uuid:service_id>/revisions/<uuid:revision_id>/", ServiceRevisionDetailAPIView.as_view(), name="service_revision_detail"),
        path("service/<uuid:service_id>/revisions/<uuid:revision_id>/rollback/", ServiceRevisionRollbackAPIView.as_view(), name="service_revision_rollback"),
        path("services/<uuid:service_id>/shell/", shell_info_apiview, name="service_shell_info"),
        path("services/<uuid:service_id>/shell/catalog/", shell_catalog_apiview, name="service_shell_catalog"),
        path("services/<uuid:service_id>/shell/session/", shell_create_apiview, name="service_shell_create"),
        path("services/<uuid:service_id>/shell/session/replace/", shell_replace_apiview, name="service_shell_replace"),
        path("services/<uuid:service_id>/shell/command/", shell_command_apiview, name="service_shell_command"),
        path("services/<uuid:service_id>/shell/close/", shell_close_apiview, name="service_shell_close"),
        path("services/<uuid:service_id>/shell/file/", shell_file_apiview, name="service_shell_file"),
        path("services/<uuid:service_id>/shell/download/", shell_download_apiview, name="service_shell_download"),
        path("services/<uuid:service_id>/shell/tree/", shell_tree_apiview, name="service_shell_tree"),
        path("services/<uuid:service_id>/shell/tree/meta/", shell_tree_meta_apiview, name="service_shell_tree_meta"),
        path("services/<uuid:service_id>/shell/audit/", shell_audit_apiview, name="service_shell_audit"),
        path("services/<uuid:service_id>/shell/audit/export/", shell_audit_export_apiview, name="service_shell_audit_export"),
        path("services/<uuid:service_id>/shell/history/", shell_history_apiview, name="service_shell_history"),
        path("services/<uuid:service_id>/shell/env/", shell_env_apiview, name="service_shell_env"),
        path("services/<uuid:service_id>/shell/health/", shell_health_apiview, name="service_shell_health"),
        # Machine-to-machine endpoint. Authentication is the per-installation
        # shared secret checked by logs.ingest_api; it is not a user API.
        path("internal/logs/ingest/", runtime_logs_ingest_apiview, name="internal_runtime_logs_ingest"),
        path("service/<uuid:pk>/logs/", service_logs_apiview, name="service_logs"),
        path("service/<uuid:pk>/logs/export/", service_logs_export_apiview, name="service_logs_export"),
        path("admin/logging/health/", logging_health_apiview, name="logging_health"),
        path("volume/<uuid:pk>/files/", volume_files_apiview, name="volume_files"),
        path("volume/<uuid:pk>/download/", volume_download_apiview, name="volume_download"),
        # ------------------------------------------------------------------
        # Service Sharing
        # ------------------------------------------------------------------
        path("services/mine/", list_my_services, name="services_mine"),
        path("services/shared/", list_shared_services, name="services_shared"),
        path("services/unified/", list_services_unified, name="services_unified"),
        path("services/share/", create_share, name="services_share_create"),
        path("services/shares/<uuid:pk>/", share_detail, name="services_share_detail"),
        path("services/shares/<uuid:pk>/permissions/", share_permissions, name="services_share_permissions"),
        path("services/shares/<uuid:pk>/events/", share_events, name="services_share_events"),
        path("services/groups/<int:group_id>/shares/", shares_for_group, name="services_group_shares"),
        path("services/shares/<uuid:pk>/leave/", leave_share, name="services_share_leave"),
        path("services/shares/<uuid:pk>/members/", share_members, name="services_share_members"),
        path("services/share-presets/", share_presets, name="services_share_presets"),
        path("services/<uuid:service_id>/access/", service_access_info, name="services_service_access"),
    ]
)
