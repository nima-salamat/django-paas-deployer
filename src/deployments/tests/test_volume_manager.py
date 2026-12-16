"""Regression tests for Docker host filesystem space checks."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import docker

import deployments.core.manager.client_manager as client_manager
import deployments.core.manager.volume_manager as volume_manager


def test_check_host_space_uses_configured_host_storage_path(monkeypatch):
    observed = []

    monkeypatch.setenv("DOCKER_HOST_STORAGE_PATH", "/host-docker-root")
    monkeypatch.setattr(
        client_manager,
        "Client",
        lambda: SimpleNamespace(
            client=SimpleNamespace(
                info=lambda: {"DockerRootDir": "/var/lib/docker"},
            )
        ),
    )

    def fake_disk_usage(path):
        observed.append(path)
        return SimpleNamespace(free=2 * 1024 * 1024 * 1024)

    monkeypatch.setattr(volume_manager.shutil, "disk_usage", fake_disk_usage)

    ok, free_mb = volume_manager.Volume.check_host_space(required_mb=1024)

    assert ok is True
    assert free_mb == 2048
    assert observed == ["/host-docker-root"]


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
    with pytest.raises(volume_manager.VolumeError, match="ownership labels do not match"):
        volume.remove()
    raw.remove.assert_not_called()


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
