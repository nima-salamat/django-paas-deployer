from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from plans.models import Plan
from services.models import Service, Volume
from users.models import User


class _FakeVolume:
    def __init__(self, attrs=None):
        self.attrs = attrs or {"Driver": "local", "Scope": "local"}


def _client(used_bytes):
    client = Mock()
    client.volumes.get.return_value = _FakeVolume()
    client.df.return_value = {
        "VolumesUsage": [
            {"Name": "vol-demo-data", "UsageData": {"Size": used_bytes, "RefCount": 1}}
        ]
    }
    return client


def test_volume_usage_thresholds_are_based_on_actual_bytes():
    from deployments.core.volume_storage import USAGE_CRITICAL, USAGE_NORMAL, USAGE_WARNING, inspect_volume_usage
    mb = 1024 * 1024
    assert inspect_volume_usage(_client(int(89.9 * mb)), "vol-demo-data", 100, threshold_percent=90).usage_state == USAGE_NORMAL
    assert inspect_volume_usage(_client(90 * mb), "vol-demo-data", 100, threshold_percent=90).usage_state == USAGE_WARNING
    assert inspect_volume_usage(_client(95 * mb), "vol-demo-data", 100, threshold_percent=90).usage_state == USAGE_WARNING
    assert inspect_volume_usage(_client(100 * mb), "vol-demo-data", 100, threshold_percent=90).usage_state == USAGE_CRITICAL
    assert inspect_volume_usage(_client(101 * mb), "vol-demo-data", 100, threshold_percent=90).usage_state == USAGE_CRITICAL


def test_unknown_docker_usage_is_not_reported_as_zero():
    from deployments.core.volume_storage import USAGE_UNKNOWN, inspect_volume_usage
    usage = inspect_volume_usage(_client(-1), "vol-demo-data", 100)
    assert usage.usage_state == USAGE_UNKNOWN
    assert usage.actual_used_bytes is None


def test_local_volume_capability_is_not_hard_enforced():
    from deployments.core.volume_storage import CAPACITY_MONITORED_ONLY, storage_capabilities
    capabilities = storage_capabilities("local", "local")
    assert capabilities.capacity_mode == CAPACITY_MONITORED_ONLY
    assert capabilities.supports_hard_capacity is False
    assert capabilities.supports_resize is False


def test_volume_api_rejects_hard_enforcement_when_local_backend_cannot_provide_it():
    from services.serializers import VolumeSerializer
    from rest_framework.exceptions import ValidationError as SerializerValidationError
    serializer = VolumeSerializer()
    try:
        serializer.validate_requested_enforcement_mode("HARD_ENFORCED")
    except SerializerValidationError as exc:
        assert "cannot guarantee hard quota enforcement" in str(exc)
    else:
        raise AssertionError("API validation silently accepted a hard quota request")


def test_volume_model_rejects_direct_hard_quota_requests_on_local_storage():
    from django.core.exceptions import ValidationError
    volume = Volume(
        name="hard-quota-model",
        user=User(),
        size_mb=8,
        requested_enforcement_mode="HARD_ENFORCED",
    )
    try:
        volume.clean()
    except ValidationError as exc:
        assert "cannot guarantee hard quota enforcement" in str(exc)
    else:
        raise AssertionError("Hard quota request was silently downgraded")


def test_unknown_volume_driver_is_explicitly_unsupported():
    from deployments.core.volume_storage import CAPACITY_UNSUPPORTED, storage_capabilities
    capabilities = storage_capabilities("vendor-driver", "global")
    assert capabilities.capacity_mode == CAPACITY_UNSUPPORTED
    assert capabilities.supports_hard_capacity is False


def test_volume_deletion_requires_exact_volume_and_user_identity_labels():
    from types import SimpleNamespace
    from deployments.core.volume_storage import docker_volume_matches_registry

    row = SimpleNamespace(pk="volume-1", user_id="user-1")
    exact = SimpleNamespace(attrs={"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "volume-1",
        "passdeployer.user": "user-1",
        "passdeployer.service": "original-service",
    }})
    generic = SimpleNamespace(attrs={"Labels": {"managed-by": "django-paas-deployer"}})
    wrong_user = SimpleNamespace(attrs={"Labels": {
        **exact.attrs["Labels"], "passdeployer.user": "another-user",
    }})
    assert docker_volume_matches_registry(exact, row, service_id="new-service")
    assert not docker_volume_matches_registry(generic, row, service_id="new-service")
    assert not docker_volume_matches_registry(wrong_user, row)


def test_storage_usage_contract_names_monitoring_and_enforcement_separately():
    from deployments.core.volume_storage import inspect_volume_usage, usage_details
    details = usage_details(inspect_volume_usage(_client(8 * 1024 * 1024), "vol-demo-data", 2))
    assert details["used_bytes"] == 8 * 1024 * 1024
    assert details["enforcement_mode"] == "MONITORED_ONLY"
    assert details["enforced"] is False


def test_registry_volume_details_read_snapshot_without_docker_calls():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from deployments.core.volume_storage import inspect_registry_volume

    name = "vol-volume-row-data"
    row = SimpleNamespace(
        pk="volume-row",
        user_id="user-row",
        service_id="service-row",
        size_mb=2,
        requested_enforcement_mode="MONITORED_ONLY",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        get_docker_volume_name=lambda: name,
        is_mounted_on_service=lambda: False,
        storage_usage_bytes=8 * 1024 * 1024,
        storage_usage_state="fresh",
        storage_usage_measured_at=datetime.now(timezone.utc),
        storage_usage_error="",
        storage_runtime_state="present",
        storage_driver="local",
        storage_scope="local",
        storage_attachments=[{"id": "container-id", "name": "app", "state": "exited", "service_id": "service-row"}],
        storage_deletion_blockers=["Docker containers are attached to this volume."],
    )
    details = inspect_registry_volume(row)
    assert details["used_bytes"] == 8 * 1024 * 1024
    assert details["enforcement_mode"] == "MONITORED_ONLY"
    assert details["volume"] == name
    assert details["user_id"] == "user-row"
    assert details["runtime_state"] == "present"
    assert details["delete_eligible"] is False
    assert details["attachments"][0]["id"] == "container-id"


def test_registry_volume_details_marks_old_usage_and_ownership_snapshots_stale():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from deployments.core.volume_storage import inspect_registry_volume

    row = SimpleNamespace(
        pk="stale-volume",
        user_id="owner-1",
        service_id=None,
        size_mb=100,
        requested_enforcement_mode="MONITORED_ONLY",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        get_docker_volume_name=lambda: "vol-stale-volume-data",
        is_mounted_on_service=lambda: False,
        storage_usage_bytes=4 * 1024 * 1024,
        storage_usage_state="fresh",
        storage_usage_measured_at=datetime.now(timezone.utc) - timedelta(hours=1),
        storage_usage_error="",
        storage_runtime_state="present",
        storage_driver="local",
        storage_scope="local",
        storage_attachments=[],
        storage_deletion_blockers=[],
    )

    details = inspect_registry_volume(row)

    assert details["used_bytes"] == 4 * 1024 * 1024
    assert details["usage_available"] is False
    assert details["usage_state"] == "stale"
    assert details["snapshot_state"] == "stale"
    assert details["snapshot_stale"] is True
    assert details["delete_eligible"] is False


def test_registry_volume_details_preserve_snapshot_error_state():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from deployments.core.volume_storage import inspect_registry_volume

    row = SimpleNamespace(
        pk="error-volume",
        user_id="owner-1",
        service_id=None,
        size_mb=100,
        requested_enforcement_mode="MONITORED_ONLY",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        get_docker_volume_name=lambda: "vol-error-volume-data",
        is_mounted_on_service=lambda: False,
        storage_usage_bytes=4096,
        storage_usage_state="error",
        storage_usage_measured_at=datetime.now(timezone.utc),
        storage_usage_error="Docker API unavailable",
        storage_runtime_state="unknown",
        storage_driver="unknown",
        storage_scope="unknown",
        storage_attachments=[],
        storage_deletion_blockers=[],
    )

    details = inspect_registry_volume(row)

    assert details["used_bytes"] == 4096
    assert details["usage_available"] is False
    assert details["snapshot_state"] == "error"
    assert details["error"] == "Docker API unavailable"
    assert details["delete_eligible"] is False


def test_volume_usage_refresh_batches_daemon_df_for_all_registered_volumes():
    from types import SimpleNamespace
    from unittest.mock import patch
    from deployments.core.volume_storage import refresh_volume_usage_snapshots

    rows = []
    docker_rows = []
    records = []
    for index in range(8):
        volume_id = f"volume-{index}"
        name = f"vol-{volume_id}-data"
        labels = {
            "managed-by": "django-paas-deployer",
            "passdeployer.volume": volume_id,
            "passdeployer.user": "owner-1",
        }
        row = SimpleNamespace(
            pk=volume_id,
            name=f"data-{index}",
            user_id="owner-1",
            service_id=None,
            service=None,
            size_mb=100,
            storage_attachments=[],
            storage_deletion_blockers=[],
            get_docker_volume_name=lambda name=name: name,
            is_mounted_on_service=lambda: False,
            save=Mock(),
        )
        rows.append(row)
        docker_rows.append(SimpleNamespace(name=name, attrs={
            "Name": name, "Driver": "local", "Scope": "local", "Labels": labels,
        }))
        records.append({"Name": name, "UsageData": {"Size": index + 1}})

    client = Mock()
    client.volumes.list.return_value = docker_rows
    client.df.return_value = {"VolumesUsage": records}
    client.containers.list.return_value = []
    with patch("services.models.Volume.objects.select_related", return_value=SimpleNamespace(all=lambda: rows)):
        result = refresh_volume_usage_snapshots(client)

    assert result["measured"] == 8
    assert result["df_calls"] == 1
    client.df.assert_called_once_with()
    client.volumes.list.assert_called_once_with()
    assert client.containers.list.call_count == 1
    assert client.containers.list.call_args.kwargs["all"] is True
    assert len(client.containers.list.call_args.kwargs["filters"]["volume"]) == 16
    assert [row.storage_usage_bytes for row in rows] == list(range(1, 9))
    assert all(row.storage_usage_state == "fresh" for row in rows)


def test_volume_usage_refresh_records_error_without_advancing_old_measurement_time():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import patch
    from deployments.core.volume_storage import refresh_volume_usage_snapshots

    measured_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    row = SimpleNamespace(
        pk="volume-error",
        name="data-error",
        user_id="owner-1",
        service_id=None,
        service=None,
        storage_usage_bytes=4096,
        storage_usage_state="fresh",
        storage_usage_measured_at=measured_at,
        storage_usage_error="",
        storage_runtime_state="present",
        storage_attachments=[],
        storage_deletion_blockers=[],
        get_docker_volume_name=lambda: "vol-volume-error-data",
        is_mounted_on_service=lambda: False,
        save=Mock(),
    )
    client = Mock()
    client.volumes.list.return_value = []
    client.df.side_effect = RuntimeError("daemon unavailable")
    with patch("services.models.Volume.objects.select_related", return_value=SimpleNamespace(all=lambda: [row])):
        result = refresh_volume_usage_snapshots(client)

    assert result["errors"] == 1
    assert row.storage_usage_state == "error"
    assert row.storage_usage_bytes == 4096
    assert row.storage_usage_measured_at == measured_at
    assert "daemon unavailable" in row.storage_usage_error


def test_logical_quota_helpers_preserve_declared_allocation_semantics():
    from unittest.mock import patch

    service = Service(plan=Plan(max_storage=1))
    with patch("services.models.Volume.objects.filter") as filter_mock:
        filter_mock.return_value.distinct.return_value.aggregate.return_value = {"s": 800}
        assert Service.get_storage_quota_mb(service) == 1024
        assert Service.get_used_storage_mb(service) == 800
        assert Service.get_remaining_storage_mb(service) == 224
        ok, _ = Service.can_allocate_storage(service, 224)
        assert ok is True
        ok, message = Service.can_allocate_storage(service, 225)
        assert ok is False
        assert "remaining 224 MB" in message


def test_service_summary_does_not_claim_physical_enforcement():
    from unittest.mock import patch
    service = Service(plan=Plan(max_storage=1))
    with patch.object(Service, "get_used_storage_mb", return_value=800), patch.object(
        Service,
        "get_actual_storage_usage",
        return_value={"measured_used_bytes": None, "measured_used_mb": None, "measured_usage_available": False},
    ):
        summary = service.storage_quota_summary()
    assert summary["quota_mode"] == "LOGICAL_ONLY"
    assert summary["enforcement_mode"] == "MONITORED_ONLY"
    assert summary["physical_enforcement"] is False
    assert "do not enforce" in summary["limitation"]


def test_volume_save_serializes_quota_with_service_row_lock():
    source = __import__("inspect").getsource(Volume.save)
    assert "select_for_update" in source
    assert "transaction.atomic" in source


def test_volume_clean_routes_quota_through_service_rule():
    source = __import__("inspect").getsource(Volume.clean)
    assert "can_allocate_storage" in source
    assert "exclude_volume_id=self.pk" in source


def test_volume_resize_guard_rejects_provisioned_backend_without_resize():
    source = __import__("inspect").getsource(Volume.clean)
    assert "supports_resize" in source
    assert "backing Docker volume" in source


def test_managed_auto_volume_requires_service_identity():
    from deployments.core.volumes import VolumeMountManager
    from deployments.core.exceptions import VolumeError
    with __import__("pytest").raises(VolumeError):
        VolumeMountManager().ensure_default_volumes([], platform="python", service_name="anonymous")

def test_volume_warning_uses_existing_deployment_event_pipeline():
    from deployments.core.types import VolumeSpec
    from deployments.core.volumes import VolumeMountManager
    from deployments.core import volume_storage

    logger = Mock()
    usage = volume_storage.VolumeUsage(
        volume="vol-demo-data",
        declared_capacity_bytes=100 * 1024 * 1024,
        actual_used_bytes=92 * 1024 * 1024,
        usage_percent=92.0,
        usage_state=volume_storage.USAGE_WARNING,
        threshold_percent=90.0,
        driver="local",
        scope="local",
        enforced=False,
        capacity_mode=volume_storage.CAPACITY_LOGICAL_ONLY,
        usage_available=True,
    )
    with patch("deployments.core.manager.client_manager.Client") as client_cls, patch("deployments.core.volume_storage.inspect_volumes_usage", return_value={"vol-demo-data": usage}), patch("deployments.core.volume_storage.usage_details", return_value={"volume": "vol-demo-data", "declared_mb": 100, "used_mb": 92, "usage_percent": 92.0, "threshold_percent": 90.0, "usage_state": "warning", "driver": "local", "scope": "local", "enforced": False, "capacity_mode": "LOGICAL_ONLY", "usage_available": True, "error": None}):
        client_cls.return_value.client = Mock()
        manager = VolumeMountManager(logger=logger)
        manager.warn_about_usage([VolumeSpec(source="vol-demo-data", target="/data", size_mb=100)])
    logger.warning.assert_called_once()
    args, kwargs = logger.warning.call_args
    assert args[0] == "volume_creation"
    assert "92.0% full" in args[1]
    assert kwargs["details"]["usage_state"] == "warning"

def test_native_volume_provisioning_accepts_legacy_registry_name_and_emits_owner_label():
    source = ( __import__("pathlib").Path(__file__).resolve().parents[2]
        / "deployments" / "core" / "volumes.py"
    ).read_text(encoding="utf-8")
    manager = ( __import__("pathlib").Path(__file__).resolve().parents[2]
        / "deployments" / "core" / "manager" / "volume_manager.py"
    ).read_text(encoding="utf-8")
    swarm = ( __import__("pathlib").Path(__file__).resolve().parents[2]
        / "deployments" / "core" / "swarm.py"
    ).read_text(encoding="utf-8")
    assert 'str(candidate.name or "") == str(volume.source)' in source
    assert '"passdeployer.service": self.service_id' in manager
    assert "VolumeMountManager().prepare(" in swarm


def test_volume_usage_reconciliation_detects_docker_orphan_and_missing_registry_volume():
    from deployments.core.volume_storage import reconcile_managed_volumes
    from unittest.mock import patch

    class DockerRow:
        def __init__(self, name):
            self.name = name
            self.attrs = {
                "Name": name,
                "Labels": {"managed-by": "django-paas-deployer"},
            }

    db_id = "12345678-1234-1234-1234-123456789abc"
    manager = Mock()
    manager.volumes.list.return_value = [
        DockerRow("vol-12345678-db-data"),
        DockerRow("vol-orphan-unregistered"),
    ]
    registry_rows = [
        {"id": db_id, "name": "db-data", "service_id": "svc-1", "size_mb": 1024, "released_at": None},
        {"id": "87654321-1234-1234-1234-123456789abc", "name": "app-data", "service_id": "svc-2", "size_mb": 512, "released_at": None},
    ]
    with patch("services.models.Volume.objects.values", return_value=registry_rows):
        result = reconcile_managed_volumes(manager)
    assert [row["volume"] for row in result["docker_orphans"]] == ["vol-orphan-unregistered"]
    assert [row["volume"] for row in result["missing_docker"]] == ["vol-87654321-app-data"]


def test_db_volume_resolution_requires_registry_identity():
    from deployments.core.db_deployer import _registered_volume_for_service
    from deployments.core.exceptions import DeploymentError
    row = Mock(size_mb=1024)
    row.get_docker_volume_name.return_value = "vol-db-canonical"
    with patch("services.models.Volume.objects.filter", return_value=[row]):
        assert _registered_volume_for_service("vol-db-canonical", "svc-1") is row
    with patch("services.models.Volume.objects.filter", return_value=[]):
        with __import__("pytest").raises(DeploymentError):
            _registered_volume_for_service("vol-unregistered", "svc-1")


def test_database_volume_docker_labels_include_registry_and_application_identity():
    from types import SimpleNamespace
    from deployments.core.db_deployer import _volume_docker_identity_kwargs
    row = SimpleNamespace(
        pk="volume-1",
        user_id="user-1",
        service_id="service-1",
        service=SimpleNamespace(source_config={"application_instance": "application-1"}),
    )
    assert _volume_docker_identity_kwargs(row, deployment_id="deployment-1") == {
        "service_id": "service-1",
        "volume_id": "volume-1",
        "user_id": "user-1",
        "application_id": "application-1",
        "deployment_id": "deployment-1",
    }


def test_db_deployer_named_volume_path_is_registry_backed():
    from deployments.core.db_deployer import DBDeployer
    source = __import__("inspect").getsource(DBDeployer.deploy)
    assert "_registered_volume_for_service" in source
    assert "DockerVolume(" in source
    assert "client.volumes.create(" not in source

def test_volume_usage_handles_missing_volume_and_docker_api_failure():
    from deployments.core.volume_storage import USAGE_UNKNOWN, inspect_volume_usage
    missing = Mock()
    missing.volumes.get.side_effect = RuntimeError("volume missing")
    usage = inspect_volume_usage(missing, "vol-missing", 100)
    assert usage.usage_state == USAGE_UNKNOWN
    assert usage.usage_available is False

    api_failure = Mock()
    api_failure.volumes.get.return_value = _FakeVolume()
    api_failure.df.side_effect = RuntimeError("docker api failed")
    usage = inspect_volume_usage(api_failure, "vol-api", 100)
    assert usage.usage_state == USAGE_UNKNOWN
    assert usage.actual_used_bytes is None


def test_volume_warning_at_100_uses_error_level_and_truthful_details():
    from deployments.core.types import VolumeSpec
    from deployments.core.volumes import VolumeMountManager
    from deployments.core import volume_storage
    logger = Mock()
    usage = volume_storage.VolumeUsage(
        volume="vol-full",
        declared_capacity_bytes=100 * 1024 * 1024,
        actual_used_bytes=101 * 1024 * 1024,
        usage_percent=101.0,
        usage_state=volume_storage.USAGE_CRITICAL,
        threshold_percent=90.0,
        driver="local",
        scope="local",
        enforced=False,
        capacity_mode=volume_storage.CAPACITY_LOGICAL_ONLY,
        usage_available=True,
    )
    with patch("deployments.core.volume_storage.inspect_volumes_usage", return_value={"vol-full": usage}), patch("deployments.core.volume_storage.usage_details", return_value={"volume": "vol-full", "declared_mb": 100, "used_mb": 101, "usage_percent": 101.0, "usage_state": "critical", "threshold_percent": 90.0, "driver": "local", "scope": "local", "enforced": False, "capacity_mode": "LOGICAL_ONLY", "usage_available": True, "error": None}), patch("deployments.core.manager.client_manager.Client") as client_cls:
        client_cls.return_value.client = Mock()
        VolumeMountManager(logger=logger).warn_about_usage([VolumeSpec(source="vol-full", target="/data", size_mb=100)])
    logger.error.assert_called_once()
    args, kwargs = logger.error.call_args
    assert args[0] == "volume_creation"
    assert "101.0%" in args[1]
    assert kwargs["details"]["capacity_mode"] == "LOGICAL_ONLY"
    assert kwargs["details"]["enforced"] is False


def test_bind_mount_is_not_reported_as_managed_volume_usage():
    from deployments.core.types import VolumeSpec
    from deployments.core.volumes import VolumeMountManager
    logger = Mock()
    with patch("deployments.core.manager.client_manager.Client") as client_cls, patch("deployments.core.volume_storage.inspect_volume_usage") as inspect:
        client_cls.return_value.client = Mock()
        VolumeMountManager(logger=logger).warn_about_usage([VolumeSpec(source="/srv/tenant", target="/data", mount_type="bind", size_mb=100)])
    inspect.assert_not_called()
    logger.warning.assert_not_called()
def test_release_transition_is_centralized_and_reclaimable():
    source = __import__("inspect").getsource(Volume.save)
    assert "previous_service_id" in source
    assert "release_transition = bool(previous_service_id and self.service_id is None)" in source
    assert "self.released_at = timezone.now()" in source
    assert "Volume.objects.select_for_update()" in source
    assert "reclaim_attempted_at" in source
    tasks = (
        __import__("pathlib").Path(__file__).resolve().parents[2]
        / "deployments" / "celery" / "tasks.py"
    ).read_text(encoding="utf-8")
    assert "reclaim_released_volumes" in tasks
    assert "released_at__lte=cutoff" in tasks
def test_unknown_usage_reaches_deployment_event_sink():
    from deployments.core.deployment_logger import DeploymentLogger
    from deployments.core.types import VolumeSpec
    from deployments.core.volumes import VolumeMountManager
    from deployments.core import volume_storage

    sink = Mock()
    logger = DeploymentLogger(deployment_id="deploy-volume-unknown", sink=sink)
    usage = volume_storage.VolumeUsage(
        volume="vol-unknown",
        declared_capacity_bytes=100 * 1024 * 1024,
        actual_used_bytes=None,
        usage_percent=None,
        usage_state=volume_storage.USAGE_UNKNOWN,
        threshold_percent=90.0,
        driver="local",
        scope="local",
        enforced=False,
        capacity_mode=volume_storage.CAPACITY_LOGICAL_ONLY,
        usage_available=False,
        error="Docker did not provide a measurable usage value.",
    )
    with patch("deployments.core.manager.client_manager.Client", return_value=Mock(client=Mock())),          patch("deployments.core.volume_storage.inspect_volume_usage", return_value=usage),          patch("deployments.core.volume_storage.usage_details", return_value={
             "volume": "vol-unknown",
             "declared_mb": 100,
             "used_mb": None,
             "usage_percent": None,
             "threshold_percent": 90.0,
             "usage_state": "usage_unavailable",
             "driver": "local",
             "scope": "local",
             "enforced": False,
             "capacity_mode": "LOGICAL_ONLY",
             "usage_available": False,
             "error": "Docker did not provide a measurable usage value.",
         }):
        VolumeMountManager(logger=logger).warn_about_usage([
            VolumeSpec(source="vol-unknown", target="/data", size_mb=100)
        ])

    sink.assert_called_once()
    event = sink.call_args.args[0]
    assert event.stage == "volume_creation"
    assert event.level == "warning"
    assert event.details["usage_state"] == "usage_unavailable"
    assert event.details["usage_available"] is False
