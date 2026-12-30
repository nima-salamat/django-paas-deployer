"""Regression tests for Docker host filesystem space checks."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import docker

import deployments.core.manager.client_manager as client_manager
import deployments.core.manager.volume_manager as volume_manager


@pytest.mark.parametrize(
    "daemon_root,client_os,endpoint,configured_root,expected_root",
    [
        ("/var/lib/docker", "windows", "npipe:////./pipe/docker_engine", "", "/var/lib/docker"),
        ("/var/lib/docker", "linux", "unix:///var/run/docker.sock", "/mnt/docker-data", "/mnt/docker-data"),
        ("/srv/docker", "windows", "tcp://docker.example:2376", "", "/srv/docker"),
    ],
)
def test_check_host_space_probes_daemon_filesystem(monkeypatch, daemon_root, client_os, endpoint, configured_root, expected_root):
    observed = {}

    class Probe:
        def start(self):
            observed["started"] = True

        def wait(self, timeout):
            observed["timeout"] = timeout
            return {"StatusCode": 0}

        def logs(self, **kwargs):
            return json.dumps({"free_bytes": 2 * 1024 * 1024 * 1024}).encode()

        def remove(self, **kwargs):
            observed["removed"] = kwargs

    class Containers:
        def create(self, **kwargs):
            observed["create"] = kwargs
            return Probe()

    client = SimpleNamespace(
        info=lambda: {"DockerRootDir": daemon_root, "OperatingSystem": client_os},
        images=SimpleNamespace(get=lambda image: object()),
        containers=Containers(),
    )
    monkeypatch.setattr(client_manager, "Client", lambda: SimpleNamespace(client=client))
    if configured_root:
        monkeypatch.setenv("DOCKER_HOST_STORAGE_PATH", configured_root)
    else:
        monkeypatch.delenv("DOCKER_HOST_STORAGE_PATH", raising=False)

    ok, free_mb = volume_manager.Volume.check_host_space(required_mb=1024)

    assert (ok, free_mb) == (True, 2048)
    assert observed["create"]["volumes"] == {expected_root: {"bind": "/host-storage", "mode": "ro"}}
    assert observed["create"]["network_mode"] == "none"
    assert observed["create"]["read_only"] is True
    assert observed["create"]["user"] == "0:0"
    assert observed["create"]["cap_drop"] == ["ALL"]
    assert observed["create"]["network_mode"] == "none"
    assert observed["create"]["security_opt"] == ["no-new-privileges:true"]
    assert observed["create"]["labels"]["passdeployer.purpose"] == "docker-storage-preflight"
    assert observed["removed"] == {"force": True}


def test_check_host_space_fails_closed_and_cleans_probe_when_measurement_fails(monkeypatch):
    probe = Mock()
    probe.start.side_effect = RuntimeError("daemon mount denied")
    client = SimpleNamespace(
        info=lambda: {"DockerRootDir": "/var/lib/docker"},
        images=SimpleNamespace(get=lambda image: object()),
        containers=SimpleNamespace(create=lambda **kwargs: probe),
    )
    monkeypatch.setattr(client_manager, "Client", lambda: SimpleNamespace(client=client))

    assert volume_manager.Volume.check_host_space(required_mb=1) == (False, -1)
    probe.remove.assert_called_once_with(force=True)
    assert volume_manager._SPACE_CHECK_DIAGNOSTICS.last_error["error"] == "daemon mount denied"


def test_volume_creation_labels_stable_owner_and_test_run(monkeypatch):
    client = Mock()
    client.volumes.create.return_value = object()
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))
    monkeypatch.setattr(volume_manager.Volume, "check_host_space", staticmethod(lambda required_mb=None: (True, 4096)))

    volume_manager.Volume(
        name="pd-test-volume",
        size_mb=2,
        require_managed=True,
        service_id="service-1",
        volume_id="volume-1",
        user_id="user-1",
        application_id="application-1",
        deployment_id="deployment-1",
        test_run_id="volume-run-1",
    ).create()

    labels = client.volumes.create.call_args.kwargs["labels"]
    assert labels == {
        "managed-by": "django-paas-deployer",
        "volume.name": "pd-test-volume",
        "passdeployer.service": "service-1",
        "passdeployer.volume": "volume-1",
        "passdeployer.user": "user-1",
        "passdeployer.application": "application-1",
        "passdeployer.created_deployment": "deployment-1",
        "passdeployer.test_run": "volume-run-1",
    }


def test_owned_volume_remove_refuses_generic_managed_label(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {"managed-by": "django-paas-deployer"}}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="preexisting-volume",
        require_managed=True,
        service_id="service-1",
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="not proven to belong"):
        volume.remove()
    raw.remove.assert_not_called()


def test_released_volume_removal_requires_provenance_history(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "volume-1",
        "passdeployer.user": "user-1",
    }}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))
    volume = volume_manager.Volume(
        name="released-no-history",
        require_managed=True,
        require_provenance=True,
        volume_id="volume-1",
        user_id="user-1",
    )

    with pytest.raises(volume_manager.VolumeError, match="no valid ownership provenance history"):
        volume.remove()
    raw.remove.assert_not_called()


def test_owned_volume_remove_refuses_any_attached_container_without_removing_it(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "volume-1",
        "passdeployer.user": "user-1",
        "passdeployer.service": "service-1",
    }}
    attached = Mock()
    attached.id = "container-1"
    client.volumes.get.return_value = raw
    client.containers.list.return_value = [attached]
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="owned-attached-volume",
        require_managed=True,
        service_id="service-1",
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="while containers are attached"):
        volume.remove()
    raw.remove.assert_not_called()
    attached.remove.assert_not_called()
    client.containers.list.assert_called_once_with(all=True, filters={"volume": "owned-attached-volume"})


def test_owned_volume_remove_uses_non_forced_daemon_delete_after_attachment_check(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "volume-1",
        "passdeployer.user": "user-1",
        "passdeployer.service": "service-1",
    }}
    client.volumes.get.return_value = raw
    client.containers.list.return_value = []
    raw.remove.side_effect = docker.errors.APIError(
        "409 Conflict: volume became attached during deletion",
        response=SimpleNamespace(status_code=409, url="", reason="Conflict"),
    )
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="owned-raced-volume",
        require_managed=True,
        service_id="service-1",
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="Failed to remove Docker volume"):
        volume.remove()
    raw.remove.assert_called_once_with(force=False)


def test_managed_volume_ensure_refuses_a_conflicting_registry_identity(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "another-volume-row",
        "passdeployer.user": "user-1",
    }}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="canonical-volume",
        require_managed=True,
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="not proven to belong"):
        volume.ensure()
    client.volumes.create.assert_not_called()


def test_managed_volume_ensure_refuses_generic_label_without_registry_identity(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {"managed-by": "django-paas-deployer"}}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="legacy-generic-volume",
        require_managed=True,
        service_id="service-1",
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="not proven to belong"):
        volume.ensure()
    client.volumes.create.assert_not_called()


def test_identity_bearing_ensure_cannot_adopt_generic_volume_even_when_legacy_flag_is_false(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {"managed-by": "django-paas-deployer"}}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="generic-identity-volume",
        require_managed=False,
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="not proven to belong"):
        volume.ensure()
    client.volumes.create.assert_not_called()


def test_managed_volume_create_requires_stable_registry_identity(monkeypatch):
    client = Mock()
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))
    volume = volume_manager.Volume(name="incomplete-owner", require_managed=True, service_id="service-1")

    with pytest.raises(volume_manager.VolumeError, match="without registry volume and user IDs"):
        volume.create()
    client.volumes.create.assert_not_called()


def test_managed_volume_ensure_allows_released_volume_with_stable_owner_labels(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "volume-1",
        "passdeployer.user": "user-1",
        "passdeployer.service": "previous-service",
        "passdeployer.application": "previous-application",
    }}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="reattached-volume",
        require_managed=True,
        service_id="current-service",
        volume_id="volume-1",
        user_id="user-1",
        application_id="current-application",
    )
    assert volume.ensure() is raw


def test_volume_create_conflict_does_not_adopt_generic_managed_volume(monkeypatch):
    client = Mock()
    client.volumes.create.side_effect = docker.errors.APIError(
        "409 Conflict",
        response=SimpleNamespace(status_code=409),
    )
    raw = Mock()
    raw.attrs = {"Labels": {"managed-by": "django-paas-deployer"}}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))
    monkeypatch.setattr(volume_manager.Volume, "check_host_space", staticmethod(lambda required_mb=None: (True, 4096)))

    volume = volume_manager.Volume(
        name="generic-conflict-volume",
        size_mb=2,
        require_managed=True,
        service_id="service-1",
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="not proven to belong"):
        volume.create()

def test_volume_remove_refuses_name_only_deletion_without_ownership_identity(monkeypatch):
    client = Mock()
    raw = Mock()
    raw.attrs = {"Labels": {"managed-by": "django-paas-deployer"}}
    client.volumes.get.return_value = raw
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    with pytest.raises(volume_manager.VolumeError, match="without an ownership identity"):
        volume_manager.Volume(name="preexisting-unowned-volume").remove()

    raw.remove.assert_not_called()
    client.containers.list.assert_not_called()


def test_ensure_can_require_an_existing_volume_without_recreating_it(monkeypatch):
    client = Mock()
    client.volumes.get.side_effect = docker.errors.NotFound("missing volume")
    monkeypatch.setattr(volume_manager.Client, "__init__", lambda self: setattr(self, "_client", client))

    volume = volume_manager.Volume(
        name="missing-persistent-volume",
        require_managed=True,
        volume_id="volume-1",
        user_id="user-1",
    )
    with pytest.raises(volume_manager.VolumeError, match="refusing to attach or recreate"):
        volume.ensure(create_if_missing=False)

    client.volumes.create.assert_not_called()


def test_registered_existing_mount_always_validates_docker_ownership_even_when_create_is_false():
    from types import SimpleNamespace
    from unittest.mock import patch

    from deployments.core.types import VolumeSpec
    from deployments.core.volumes import VolumeMountManager

    registry_volume = SimpleNamespace(
        pk="volume-1",
        user_id="user-1",
        name="data",
        size_mb=8,
        service=SimpleNamespace(source_config={}),
        get_docker_volume_name=lambda: "vol-volume-1-data",
    )
    docker_manager = Mock()
    docker_manager.ensure.side_effect = volume_manager.VolumeError(
        "Docker volume is not proven to belong to this registry owner."
    )

    with (
        patch("services.models.Volume.objects.filter", return_value=[registry_volume]),
        patch("deployments.core.volumes.Volume", return_value=docker_manager) as manager_factory,
    ):
        with pytest.raises(volume_manager.VolumeError, match="not proven to belong"):
            VolumeMountManager().prepare(
                [VolumeSpec(
                    source="vol-volume-1-data",
                    target="/data",
                    create=False,
                    size_mb=8,
                )],
                service_id="service-1",
            )

    manager_kwargs = manager_factory.call_args.kwargs
    assert manager_kwargs["require_managed"] is True
    assert manager_kwargs["volume_id"] == "volume-1"
    assert manager_kwargs["user_id"] == "user-1"
    assert manager_kwargs["service_id"] == "service-1"
    docker_manager.ensure.assert_called_once_with(create_if_missing=False)




def test_compose_workers_do_not_pass_a_container_mountpoint_as_daemon_storage_path():
    from pathlib import Path

    repository_root = Path(__file__).resolve().parents[3]
    compose = (repository_root / "compose.yaml").read_text(encoding="utf-8")

    # Docker interprets bind sources on the daemon host, not inside the
    # Celery worker. The daemon-side probe must use DockerRootDir from
    # client.info() unless an operator explicitly configures a daemon path.
    assert "/var/lib/docker:/host-docker-root:ro" not in compose
    assert "DOCKER_HOST_STORAGE_PATH: /host-docker-root" not in compose


def test_check_host_space_pulls_missing_probe_image_before_container_create(monkeypatch):
    image = "registry.example.test/python:3.11-slim"

    class Probe:
        def start(self):
            return None

        def wait(self, timeout):
            return {"StatusCode": 0}

        def logs(self, **kwargs):
            return json.dumps({"free_bytes": 2 * 1024 * 1024 * 1024}).encode()

        def remove(self, **kwargs):
            return None

    images = Mock()
    images.get.side_effect = docker.errors.ImageNotFound("probe image missing")
    images.pull.return_value = object()
    client = SimpleNamespace(
        info=lambda: {"DockerRootDir": "/var/lib/docker"},
        images=images,
        containers=SimpleNamespace(create=lambda **kwargs: Probe()),
    )
    monkeypatch.setattr(client_manager, "Client", lambda: SimpleNamespace(client=client))
    from django.conf import settings
    monkeypatch.setattr(settings, "DOCKER_STORAGE_PROBE_IMAGE", image, raising=False)

    ok, free_mb = volume_manager.Volume.check_host_space(required_mb=1024)

    assert (ok, free_mb) == (True, 2048)
    images.get.assert_called_once_with(image)
    images.pull.assert_called_once_with(image)


def test_check_host_space_uses_configured_docker_mirror_for_official_probe_image(monkeypatch):
    image = "python:3.11-slim@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    mirrored_image = (
        "docker.arvancloud.ir/python:3.11-slim@"
        "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )

    class Probe:
        def start(self):
            return None

        def wait(self, timeout):
            return {"StatusCode": 0}

        def logs(self, **kwargs):
            return json.dumps({"free_bytes": 2 * 1024 * 1024 * 1024}).encode()

        def remove(self, **kwargs):
            return None

    images = Mock()
    images.get.side_effect = docker.errors.ImageNotFound("probe image missing")
    images.pull.return_value = object()
    client = SimpleNamespace(
        info=lambda: {"DockerRootDir": "/var/lib/docker"},
        images=images,
        containers=SimpleNamespace(create=lambda **kwargs: Probe()),
    )
    monkeypatch.setattr(client_manager, "Client", lambda: SimpleNamespace(client=client))
    monkeypatch.setenv("DOCKER_MIRROR", "docker.arvancloud.ir")
    from django.conf import settings
    monkeypatch.setattr(settings, "DOCKER_STORAGE_PROBE_IMAGE", image, raising=False)

    ok, free_mb = volume_manager.Volume.check_host_space(required_mb=1024)

    assert (ok, free_mb) == (True, 2048)
    images.get.assert_called_once_with(mirrored_image)
    images.pull.assert_called_once_with(mirrored_image)


def test_volume_create_reports_the_actual_storage_probe_failure(monkeypatch):
    diagnostic = {
        "exception_type": "PermissionError",
        "error": "[Errno 13] Permission denied: '/host-storage'",
        "docker_storage_path": "/var/lib/docker",
        "probe_image": "docker.arvancloud.ir/python:3.11-slim",
    }

    def unavailable_probe(required_mb=None):
        volume_manager._SPACE_CHECK_DIAGNOSTICS.last_error = diagnostic
        return False, -1

    monkeypatch.setattr(
        volume_manager.Volume,
        "check_host_space",
        staticmethod(unavailable_probe),
    )
    managed_volume = volume_manager.Volume(
        name="pd-probe-permission-test",
        size_mb=16,
        require_managed=False,
    )

    with pytest.raises(volume_manager.VolumeError) as raised:
        managed_volume.create()

    assert raised.value.details["check"] == "unavailable"
    assert raised.value.details["probe_error"] == diagnostic
    assert raised.value.details["probe_error"]["exception_type"] == "PermissionError"
