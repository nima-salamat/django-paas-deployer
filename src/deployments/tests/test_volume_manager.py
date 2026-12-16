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
    assert observed["create"]["labels"]["passdeployer.purpose"] == "docker-storage-preflight"
    assert observed["removed"] == {"force": True}


def test_check_host_space_fails_closed_and_cleans_probe_when_measurement_fails(monkeypatch):
    probe = Mock()
    probe.start.side_effect = RuntimeError("daemon mount denied")
    client = SimpleNamespace(
        info=lambda: {"DockerRootDir": "/var/lib/docker"},
        containers=SimpleNamespace(create=lambda **kwargs: probe),
    )
    monkeypatch.setattr(client_manager, "Client", lambda: SimpleNamespace(client=client))

    assert volume_manager.Volume.check_host_space(required_mb=1) == (False, -1)
    probe.remove.assert_called_once_with(force=True)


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
