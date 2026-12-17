from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from deployments.core.db_deployer import DBDeployer




def test_image_pull_failure_is_user_friendly_and_retryable_for_mirror_dns_timeout():
    from deployments.core.db_deployer import _format_image_pull_failure

    class MirrorDnsTimeout(Exception):
        status_code = 500

    exc = MirrorDnsTimeout(
        '500 Server Error: failed to resolve reference "docker.arvancloud.ir/mariadb:11": '
        'dial tcp: lookup docker.arvancloud.ir on 127.0.0.53:53: i/o timeout'
    )
    message, details = _format_image_pull_failure(
        "docker.arvancloud.ir/mariadb:11",
        exc,
    )

    assert "could not reach" in message.lower()
    assert "dns/network" in message.lower()
    assert "retry" in message.lower()
    assert details["retryable"] is True
    assert details["reason_code"] == "transient_http"
    assert "technical_error" in details


def test_db_deploy_retry_path_allows_same_owned_celery_task_to_resume_running_deploy():
    from pathlib import Path
    import inspect
    from deployments.celery.tasks import _lock_for_db_deploy, run_db_deploy

    source = inspect.getsource(_lock_for_db_deploy)
    task_source = inspect.getsource(run_db_deploy)
    assert "allow_owned_retry" in source
    assert "owned_retry" in source
    assert "allow_owned_retry=bool(getattr(self.request, \"retries\", 0))" in task_source
    assert "result_details.get(\"retryable\")" in task_source
    assert "self.retry(exc=retry_error" in task_source


def test_standalone_database_replica_resolution_fails_closed():
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import _resolve_db_replicas

    assert _resolve_db_replicas({}) == 1
    assert _resolve_db_replicas({"replicas": 1, "processes": [{"name": "web", "replicas": 1}]}) == 1
    for cfg in ({"replicas": True}, {"replicas": 1.5}, {"replicas": "1.5"}):
        try:
            _resolve_db_replicas(cfg)
        except DeploymentError as exc:
            assert exc.code == "DATABASE_REPLICA_COUNT_INVALID"
        else:
            raise AssertionError(f"Non-integer database replica count was accepted: {cfg!r}")

    for cfg in (
        {"replicas": 2},
        {"processes": [{"name": "web", "replicas": 3}]},
        {"processes": [{"name": "database", "replicas": 4}]},
    ):
        try:
            _resolve_db_replicas(cfg)
        except DeploymentError as exc:
            assert exc.code == "DATABASE_CLUSTER_UNSUPPORTED"
        else:
            raise AssertionError(f"Unsafe database replica configuration was accepted: {cfg!r}")


def test_ready_app_database_deploy_uses_single_standalone_replica():
    runtime = MagicMock()
    runtime.apply_external_image_service.return_value = SimpleNamespace(
        service_id="swarm-service",
        replicas_running=1,
    )

    cfg = {
        "application_instance": "app-123",
        "catalog_service_key": "mariadb",
        "processes": [{"name": "web", "process_type": "database", "replicas": 1, "enabled": True}],
        "max_cpu": 1.0,
        "max_ram": 512,
        "username": "app",
        "password": "secret",
        "root_password": "root-secret",
        "database": "wordpress",
    }

    with patch("deployments.core.db_deployer.SwarmRuntime", return_value=runtime):
        result = DBDeployer()._deploy_swarm_database(
            service_id="svc-123",
            container_name="app-svc123-mariadb-mariadb",
            platform="redis",
            full_image="redis:7-alpine",
            environment={},
            command=None,
            networks=["net-app123"],
            volume_binds={},
            target_port=6379,
            published_port=None,
            host_port=None,
            cfg=cfg,
            force_reinit=False,
            deployment_id="dep-123",
            log=MagicMock(),
            registry_volume_rows={},
        )

    assert result.success is True
    assert runtime.apply_external_image_service.call_args.kwargs["replicas"] == 1


def test_ready_app_database_deploy_propagates_application_identity_labels():
    runtime = MagicMock()
    runtime.apply_external_image_service.return_value = SimpleNamespace(
        service_id="swarm-service",
        replicas_running=1,
    )

    cfg = {
        "application_instance": "app-123",
        "catalog_service_key": "mariadb",
        "max_cpu": 1.0,
        "max_ram": 512,
        "username": "app",
        "password": "secret",
        "root_password": "root-secret",
        "database": "wordpress",
    }

    with patch("deployments.core.db_deployer.SwarmRuntime", return_value=runtime):
        result = DBDeployer()._deploy_swarm_database(
            service_id="svc-123",
            container_name="app-svc123-mariadb-mariadb",
            platform="redis",
            full_image="redis:7-alpine",
            environment={},
            command=None,
            networks=["net-app123"],
            volume_binds={},
            target_port=6379,
            published_port=None,
            host_port=None,
            cfg=cfg,
            force_reinit=False,
            deployment_id="dep-123",
            log=MagicMock(),
            registry_volume_rows={},
        )

    assert result.success is True
    kwargs = runtime.apply_external_image_service.call_args.kwargs
    assert kwargs["labels"]["application.id"] == "app-123"
    assert kwargs["labels"]["application.service"] == "mariadb"
    assert kwargs["labels"]["passdeployer.process"] == "database"


def test_db_misroute_preserves_original_celery_owner_and_plan_authority():
    from deployments.celery.tasks import deploy
    import inspect

    source = inspect.getsource(deploy)
    assert 'getattr(getattr(deploy_item.service, "plan", None), "platform", "")' in source
    assert 'run_db_deploy.apply(' in source
    assert 'task_id=str(self.request.id)' in source
    assert 'run_db_deploy.delay(str(deploy_id))' not in source

def test_db_default_volume_is_created_for_data_directory_when_side_volume_exists():
    from deployments.celery.tasks import _ensure_default_db_volume
    from unittest.mock import MagicMock, patch

    service = MagicMock()
    service.pk = "12345678-1234-1234-1234-123456789abc"
    service.id = type("UUID", (), {"hex": "12345678123412341234123456789abc"})()
    service.user = object()
    service.can_allocate_storage.return_value = (True, "")
    side = MagicMock()
    side.is_mounted_on_service.return_value = True
    side.get_bind_for_service.return_value = "/backups"
    manager = MagicMock()
    manager.filter.return_value.order_by.return_value = [side]
    created = MagicMock()
    created.get_docker_volume_name.return_value = "vol-data"
    with patch("services.models.Volume.objects", manager):
        manager.create.return_value = created
        result = _ensure_default_db_volume("postgresql", service)

    assert result["target"] == "/var/lib/postgresql/data"
    assert manager.create.call_args.kwargs["default_bind"] == "/var/lib/postgresql/data"




def test_database_container_identity_requires_passdeployer_database_provenance():
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import _assert_database_container_identity

    labels = {
        "managed-by": "django-paas-deployer",
        "platform-type": "DB",
        "platform": "mariadb",
        "service.id": "service-123",
        "passdeployer.service": "service-123",
    }
    container = SimpleNamespace(labels=labels, attrs={})

    assert _assert_database_container_identity(
        container,
        container_name="db-service-123",
        platform="mariadb",
        service_id="service-123",
    ) == labels

    for bad_labels in (
        {**labels, "service.id": "another-service"},
        {**labels, "managed-by": "untrusted"},
        {**labels, "platform-type": "APP"},
        {**labels, "platform": "postgresql"},
    ):
        candidate = SimpleNamespace(labels=bad_labels, attrs={})
        try:
            _assert_database_container_identity(
                candidate,
                container_name="db-service-123",
                platform="mariadb",
                service_id="service-123",
            )
        except DeploymentError:
            continue
        raise AssertionError(f"Unowned database container accepted: {bad_labels!r}")


def test_database_container_identity_accepts_strict_legacy_managed_database():
    from deployments.core.db_deployer import _assert_database_container_identity

    legacy = SimpleNamespace(
        labels={
            "managed-by": "django-paas-deployer",
            "platform-type": "DB",
            "platform": "postgresql",
        },
        attrs={},
    )
    _assert_database_container_identity(
        legacy,
        container_name="db-legacy-service",
        platform="postgresql",
        service_id="service-legacy",
    )


def test_database_container_identity_rejects_ownerless_unknown_container():
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import _assert_database_container_identity

    unknown = SimpleNamespace(
        labels={"managed-by": "django-paas-deployer"},
        attrs={},
    )
    try:
        _assert_database_container_identity(
            unknown,
            container_name="db-suspect",
            service_id="service-123",
        )
    except DeploymentError as exc:
        assert exc.code == "DATABASE_CONTAINER_OWNERSHIP_MISMATCH"
    else:
        raise AssertionError("An unclassified container was accepted as a database runtime.")


def test_database_remove_validates_owner_before_stopping_or_deleting():
    from deployments.common.exceptions import DeploymentError
    container = MagicMock()
    container.status = "running"
    container.labels = {
        "managed-by": "django-paas-deployer",
        "platform-type": "DB",
        "platform": "mariadb",
        "service.id": "another-service",
    }
    client = MagicMock()
    client.containers.get.return_value = container

    fake_service = SimpleNamespace(
        get_docker_service_name=lambda: "db-service-123",
    )
    with patch("services.models.Service.objects.get", return_value=fake_service), \
         patch("deployments.core.db_deployer.swarm_enabled", return_value=False), \
         patch("deployments.core.db_deployer.Client") as client_cls:
        client_cls.return_value.return_value = client
        try:
            DBDeployer().remove("db-service-123", service_id="service-123")
        except DeploymentError as exc:
            assert exc.code == "DATABASE_CONTAINER_OWNERSHIP_MISMATCH"
        else:
            raise AssertionError("DBDeployer removed a database owned by another service.")

    container.stop.assert_not_called()
    container.remove.assert_not_called()



def test_database_rebuild_api_does_not_bypass_dbdeployer_ownership_rejection():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[2] / "deploy" / "apis.py"
    ).read_text(encoding="utf-8")
    # The DB-specific removal must happen before this guarded app-only
    # fallback. The fallback intentionally never sees a DB service.
    before_app_fallback, guarded = source.split(
        "if teardown_error is not None and not is_db:", 1
    )
    fallback_body = guarded.split("# Docker teardown is complete.", 1)[0]
    assert "DBDeployer().remove(container_name, service_id=str(service.pk))" in before_app_fallback
    assert "Container(name=container_name)" not in fallback_body
    assert "SwarmRuntime().remove_service_group(str(service.pk))" in fallback_body



def test_database_remove_requires_service_owner_identity(monkeypatch):
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import DBDeployer

    docker_factory = MagicMock()
    monkeypatch.setattr("deployments.core.db_deployer.Client", docker_factory)
    try:
        DBDeployer().remove("db-ownerless")
    except DeploymentError as exc:
        assert exc.code == "DATABASE_SERVICE_OWNER_REQUIRED"
    else:
        raise AssertionError("DBDeployer.remove accepted a name-only deletion request.")
    docker_factory.assert_not_called()


def test_database_swarm_remove_requires_and_forwards_service_owner(monkeypatch):
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import DBDeployer

    observed = {}

    class FakeSwarmRuntime:
        def remove(self, name, *, service_id=None):
            observed.update(name=name, service_id=service_id)

    fake_service = SimpleNamespace(
        get_docker_service_name=lambda: "db-owned",
    )
    monkeypatch.setattr("services.models.Service.objects.get", lambda pk: fake_service)
    monkeypatch.setattr("deployments.core.db_deployer.swarm_enabled", lambda: True)
    monkeypatch.setattr("deployments.core.db_deployer.SwarmRuntime", FakeSwarmRuntime)

    try:
        DBDeployer().remove("db-ownerless")
    except DeploymentError as exc:
        assert exc.code == "DATABASE_SERVICE_OWNER_REQUIRED"
    else:
        raise AssertionError("Swarm DB removal accepted no service identity.")

    DBDeployer().remove("db-owned", service_id="service-123")
    assert observed == {"name": "db-owned", "service_id": "service-123"}



def test_database_remove_binds_legacy_runtime_name_to_persisted_service(monkeypatch):
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import _assert_database_service_container_name

    fake_service = SimpleNamespace(
        get_docker_service_name=lambda: "db-canonical-service",
    )
    monkeypatch.setattr("services.models.Service.objects.get", lambda pk: fake_service)

    _assert_database_service_container_name(
        "db-canonical-service",
        service_id="service-123",
    )

    for name, code in (
        ("db-another-service", "DATABASE_CONTAINER_NAME_MISMATCH"),
        ("", "DATABASE_CONTAINER_NAME_MISMATCH"),
    ):
        try:
            _assert_database_service_container_name(name, service_id="service-123")
        except DeploymentError as exc:
            assert exc.code == code
        else:
            raise AssertionError("A DB runtime name not bound to the Service was accepted.")


def test_database_remove_refuses_missing_service_before_touching_docker(monkeypatch):
    from deployments.common.exceptions import DeploymentError
    from deployments.core.db_deployer import _assert_database_service_container_name
    from services.models import Service

    def missing_service(*, pk):
        raise Service.DoesNotExist()

    monkeypatch.setattr("services.models.Service.objects.get", missing_service)
    try:
        _assert_database_service_container_name(
            "db-legacy-service",
            service_id="deleted-service",
        )
    except DeploymentError as exc:
        assert exc.code == "DATABASE_SERVICE_OWNER_NOT_FOUND"
    else:
        raise AssertionError("A deleted Service identity was accepted.")
