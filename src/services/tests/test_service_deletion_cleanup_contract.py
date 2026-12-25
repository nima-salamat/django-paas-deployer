from pathlib import Path
from django.db.models.deletion import DO_NOTHING


ROOT = Path(__file__).resolve().parents[2]


def test_service_cleanup_covers_external_logs_and_revision_artifacts():
    signals = (ROOT / "services" / "signals.py").read_text(encoding="utf-8")
    service_cleanup = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")
    resource_cleanup = (ROOT / "services" / "cleanup" / "resources.py").read_text(encoding="utf-8")

    assert "@receiver(post_delete, sender=Service)" in signals
    assert "_cleanup_service_log_records(instance.pk)" in signals
    for model_name in (
        "DeployLog",
        "ServiceLogEntry",
        "ServiceLogStream",
        "ServiceLogUsage",
        "LogUsageDaily",
    ):
        assert model_name in service_cleanup

    assert "@receiver(pre_delete, sender=ServiceRevision)" in signals
    assert "artifact.delete(save=False)" in resource_cleanup

def test_service_runtime_cleanup_fails_closed_for_owned_resources():
    signals = (ROOT / "services" / "signals.py").read_text(encoding="utf-8")
    service_cleanup = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")

    for required in (
        "Failed to remove Swarm runtime for service",
        "Refusing to delete service",
        "Failed to remove application image(s)",
        "list_images(all=True)",
        "owned_by_label = label_owner == owner_id",
        "other_deployment_ids",
        "other_swarm_service_ids",
    ):
        assert required in service_cleanup

    signal = signals.split("def delete_deploy_before_delete_service", 1)[1].split(
        "@receiver(pre_delete, sender=Volume)", 1
    )[0]
    assert "cleanup_service_resources(instance)" in signal
    # The receiver intentionally has no catch block: failed ownership/cleanup
    # checks must propagate so Django cannot silently delete the Service row.
    assert "except " not in signal

def test_private_network_cleanup_checks_explicit_service_attachments():
    source = (ROOT / "services" / "cleanup" / "resources.py").read_text(encoding="utf-8")

    assert "ServiceNetworkAttachment.objects.filter(network_id=instance.pk)" in source
    assert "Cannot delete private network" in source
    assert 'labels.get("managed-by") != "django-paas-deployer"' in source

def test_user_signal_does_not_bypass_private_network_ownership_cleanup():
    source = (ROOT / "users" / "signals.py").read_text(encoding="utf-8")

    assert "PrivateNetwork.pre_delete" in source
    assert "DockerNetwork" not in source


def test_deploylog_relations_do_not_cascade_across_database():
    from deploy.models import DeployLog

    assert DeployLog._meta.get_field("service").remote_field.on_delete is DO_NOTHING
    assert DeployLog._meta.get_field("deploy").remote_field.on_delete is DO_NOTHING


def test_service_api_delete_runs_cleanup_before_django_collects_protected_revisions():
    source = (ROOT / "services" / "api" / "user_services.py").read_text(encoding="utf-8")
    signals = (ROOT / "services" / "signals.py").read_text(encoding="utf-8")
    coordinator = (ROOT / "services" / "deletion.py").read_text(encoding="utf-8")

    destroy = source.split("    def destroy(self, request, pk=None", 1)[1].split(
        "    def retrieve(", 1
    )[0]
    assert "delete_service_with_runtime_cleanup(service.pk)" in destroy
    assert "_purge_service_runtime(service)" not in destroy
    assert "cleanup_resources=cleanup_service_resources" in signals
    assert "delete_row=delete_service_row_after_cleanup" in signals
    assert "self.cleanup_resources(service)" in coordinator
    assert "self.delete_row(service)" in coordinator
    assert coordinator.index("self.cleanup_resources(service)") < coordinator.index(
        "self.delete_row(service)"
    )
    assert "acquire_service_deployment_transaction_lock" in coordinator

def test_service_delete_reclaims_only_unshared_application_cache_images():
    source = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")
    build_cache = (ROOT / "deploy" / "build_cache.py").read_text(encoding="utf-8")

    assert "def _cleanup_service_cache_images(service: Service, *, image_repository:" in source
    assert "BuildCacheArtifact.objects.filter(" in source
    assert "BaseRuntimeImage.objects.filter(" in source
    assert "client.containers.list(all=True)" in source
    assert "image_ids - protected_ids" in source
    assert "release_application_image_references" in source
    assert "client.images.remove(ref, force=False)" in build_cache

def test_cache_cleanup_reads_container_image_id_without_inspecting_image():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from services import signals

    class ContainerWithMissingImage:
        attrs = {"Image": "sha256:missing"}

        @property
        def image(self):
            raise AssertionError("cache cleanup must not inspect a possibly missing image")

    first_qs = MagicMock()
    first_qs.values_list.return_value = [("sha256:missing", "cache-ref")]
    second_qs = MagicMock()
    second_qs.exclude.return_value.values_list.return_value = []
    base_qs = MagicMock()
    base_qs.values_list.return_value = []

    artifact_manager = MagicMock()
    artifact_manager.filter.side_effect = [first_qs, second_qs]
    base_manager = MagicMock()
    base_manager.filter.return_value = base_qs
    deploy_manager = MagicMock()
    deploy_manager.exclude.return_value.exclude.return_value.values_list.return_value = []

    client = SimpleNamespace(
        containers=SimpleNamespace(list=MagicMock(return_value=[ContainerWithMissingImage()])),
        images=SimpleNamespace(remove=MagicMock()),
    )
    service = SimpleNamespace(pk="svc-1", name="wordpress")

    with (
        patch("deploy.build_cache.BuildCacheArtifact.objects", artifact_manager),
        patch("deploy.models.BaseRuntimeImage.objects", base_manager),
        patch("deploy.models.Deploy.objects", deploy_manager),
        patch("deployments.core.manager.client_manager.get_docker_client", return_value=client),
    ):
        signals._cleanup_service_cache_images(service)

    client.images.remove.assert_not_called()


def test_service_swarm_cleanup_uses_pre_delete_instance():
    signal_source = (ROOT / "services" / "signals.py").read_text(encoding="utf-8")
    service_source = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")

    assert "SwarmRuntime().remove_service_group(str(service.pk))" in service_source
    assert "def delete_deploy_before_delete_service" in signal_source
    assert "cleanup_service_resources(instance)" in signal_source

def test_service_swarm_cleanup_executes_with_signal_instance():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import patch

    from services import signals
    from services.cleanup import service as service_cleanup

    service_id = "3bd97fea-22a7-4c8f-beae-7b7405ad2c74"
    instance = SimpleNamespace(
        pk=service_id,
        name="asdf",
        get_docker_service_name=lambda: "app-3bd97fea-asdf",
        plan=SimpleNamespace(platform="python", plan_type="application"),
        selected_deploy=None,
    )

    with (
        patch.object(service_cleanup, "_cancel_active_deployments_for_service"),
        patch.object(service_cleanup, "SwarmRuntime") as runtime_class,
        patch.object(service_cleanup, "Container") as container_class,
        patch.object(service_cleanup, "Image"),
        patch.object(service_cleanup, "_cleanup_service_cache_images"),
        patch.object(service_cleanup, "_cleanup_service_volumes"),
        patch.object(service_cleanup, "_cleanup_service_releases"),
        patch(
            "deployments.core.state.locks.acquire_service_deployment_transaction_lock",
            return_value=nullcontext(),
        ),
        patch("services.lifecycle.bump_lifecycle", return_value=1),
    ):
        container_class.return_value.exists.return_value = False

        signals.delete_deploy_before_delete_service(None, instance)

    runtime_class.return_value.remove_service_group.assert_called_once_with(service_id)

def test_service_cleanup_recovers_owned_stale_volume_attachments():
    source = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")
    assert "volume is in use" in source
    assert 'client.containers.list(all=True, filters={"volume": docker_name})' in source
    assert 'labels.get("passdeployer.service")' in source
    assert "raw.remove(force=True)" in source
    assert "require_managed=True" in source
    assert "never force-delete an attached volume" in source or "never force-delete an attached volume" in source.lower()

def test_ready_app_delete_preflights_all_child_resources_before_deleting_rows():
    source = (ROOT / "app_catalog" / "executor.py").read_text(encoding="utf-8")
    delete_section = source.split("def cleanup_terminal_application", 1)[1].split(
        "def _dependency_map", 1
    )[0]
    assert "deletion_pending" in delete_section
    assert "self._fence_children_for_deletion()" in delete_section
    assert "for service in service_rows:" in delete_section
    assert "cleanup_service_resources(service)" in delete_section
    assert "delete_service_row_after_cleanup(service)" in delete_section
    assert delete_section.index("self._fence_children_for_deletion()") < delete_section.index(
        "cleanup_service_resources(service)"
    )



def test_legacy_catalog_volume_wins_over_stale_unowned_canonical_shadow():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from services import signals
    from services.cleanup import service as service_cleanup

    service_id = "8e572596-a3d4-4025-9d0e-16e938395c52"
    legacy_name = "cat-8e572596-wordpress-files"
    canonical_name = "vol-12345678-wordpress-files"

    registry_volume = SimpleNamespace(
        pk="vol-row-1",
        user_id="user-1",
        name=legacy_name,
        service_id=service_id,
        get_docker_volume_name=lambda: canonical_name,
        delete=MagicMock(),
    )
    service = SimpleNamespace(pk=service_id, user_id="user-1", name="blog-wordpress-docker")

    canonical_raw = SimpleNamespace(attrs={"Labels": {}})
    legacy_raw = SimpleNamespace(attrs={"Labels": {
        "managed-by": "django-paas-deployer",
        "passdeployer.volume": "vol-row-1",
        "passdeployer.user": "user-1",
        "passdeployer.service": service_id,
    }})
    probes = {}

    def docker_volume(name, **identity):
        probe = SimpleNamespace(client=SimpleNamespace(volumes=SimpleNamespace(get=MagicMock())))
        if name == canonical_name:
            probe.client.volumes.get.return_value = canonical_raw
        elif name == legacy_name:
            probe.client.volumes.get.return_value = legacy_raw
        else:
            raise AssertionError(f"unexpected Docker volume lookup: {name}")
        probes[name] = {"probe": probe, "identity": identity}
        return probe

    volumes_qs = MagicMock()
    volumes_qs.__iter__.return_value = iter([registry_volume])

    with (
        patch.object(signals.Volume.objects, "filter", return_value=volumes_qs),
        patch.object(service_cleanup, "DockerVolume", side_effect=docker_volume),
        patch.object(service_cleanup, "_remove_owned_docker_volume") as remove_owned,
    ):
        signals._cleanup_service_volumes(service)

    remove_owned.assert_called_once()
    assert remove_owned.call_args.args[2] == legacy_name
    assert probes[legacy_name]["identity"] == {
        "require_managed": True,
        "volume_id": "vol-row-1",
        "user_id": "user-1",
        "service_id": service_id,
        "application_id": "",
    }
    registry_volume.delete.assert_called_once_with()

def test_legacy_catalog_volume_preserves_unlabeled_canonical_volume_when_legacy_is_absent():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from services import signals
    from services.cleanup import service as service_cleanup

    service_id = "8e572596-a3d4-4025-9d0e-16e938395c52"
    legacy_name = "cat-8e572596-wordpress-files"
    canonical_name = "vol-12345678-wordpress-files"

    registry_volume = SimpleNamespace(
        pk="vol-row-1",
        user_id="user-1",
        name=legacy_name,
        service_id=service_id,
        get_docker_volume_name=lambda: canonical_name,
        delete=MagicMock(),
    )
    service = SimpleNamespace(pk=service_id, user_id="user-1", name="blog-wordpress-docker")

    canonical_raw = SimpleNamespace(attrs={"Labels": {"managed-by": "django-paas-deployer"}})

    def docker_volume(name, **identity):
        assert name in {legacy_name, canonical_name}
        def get_volume(candidate):
            if candidate == legacy_name:
                raise signals.docker.errors.NotFound("legacy volume is absent")
            assert candidate == canonical_name
            return canonical_raw
        return SimpleNamespace(
            client=SimpleNamespace(
                volumes=SimpleNamespace(get=get_volume)
            )
        )

    volumes_qs = MagicMock()
    volumes_qs.__iter__.return_value = iter([registry_volume])

    with (
        patch.object(signals.Volume.objects, "filter", return_value=volumes_qs),
        patch.object(service_cleanup, "DockerVolume", side_effect=docker_volume),
        patch.object(service_cleanup, "_remove_owned_docker_volume") as remove_owned,
    ):
        with __import__("pytest").raises(RuntimeError, match="ownership labels must match"):
            signals._cleanup_service_volumes(service)

    remove_owned.assert_not_called()
    registry_volume.delete.assert_not_called()

def test_volume_pre_delete_skips_when_parent_cleanup_already_removed_docker_volume():
    from types import SimpleNamespace
    from unittest.mock import patch

    from services import signals
    from services.cleanup import resources as resource_cleanup

    instance = SimpleNamespace(
        name="cat-8e572596-wordpress-files",
        _docker_cleanup_completed=True,
    )

    with patch.object(resource_cleanup, "DockerVolume") as docker_volume:
        signals.cleanup_volume_on_delete(None, instance)

    docker_volume.assert_not_called()

def test_volume_pre_delete_refuses_generic_managed_label_without_registry_identity():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    import pytest

    from services import signals
    from services.cleanup import resources as resource_cleanup

    raw = SimpleNamespace(attrs={"Labels": {"managed-by": "django-paas-deployer"}})
    docker_volume = SimpleNamespace(
        client=SimpleNamespace(volumes=SimpleNamespace(get=MagicMock(return_value=raw)))
    )
    instance = SimpleNamespace(
        pk="volume-row-1",
        name="tenant-data",
        user_id="user-1",
        service_id="service-1",
        get_docker_volume_name=lambda: "vol-1234-tenant-data",
    )
    with patch.object(resource_cleanup, "DockerVolume", return_value=docker_volume):
        with pytest.raises(RuntimeError, match="ownership labels must match"):
            signals.cleanup_volume_on_delete(None, instance)

def test_in_use_managed_volume_cleanup_removes_owned_task_container_then_retries():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from services import signals

    class VolumeInUseError(Exception):
        pass

    service = SimpleNamespace(pk="svc-1", name="mariadb")
    attached = SimpleNamespace(
        id="task-container-1",
        name="app-svc-1-mariadb",
        status="running",
        labels={"managed-by": "django-paas-deployer", "passdeployer.service": "svc-1"},
    )
    attached.reload = Mock()
    attached.stop = Mock()
    attached.remove = Mock()

    client = SimpleNamespace(
        containers=SimpleNamespace(
            list=Mock(return_value=[attached]),
        )
    )

    docker_volume = SimpleNamespace(client=client)
    remove_calls = {"count": 0}

    def remove_volume():
        remove_calls["count"] += 1
        if remove_calls["count"] == 1:
            raise VolumeInUseError("409 Conflict: volume is in use")
        return True

    docker_volume.remove = remove_volume

    signals._remove_owned_docker_volume(service, docker_volume, "cat-mariadb")

    assert remove_calls["count"] == 2
    attached.stop.assert_called_once_with(timeout=10)
    attached.remove.assert_called_once_with(force=True)




def test_cache_cleanup_releases_owned_tag_without_force_deleting_shared_image():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from services import signals

    class FakeImage:
        id = "sha256:" + "a" * 64
        def __init__(self, tags):
            self.tags = list(tags)
            self.attrs = {
                "RepoTags": list(tags),
                "Config": {"Labels": {"io.passdeployer.service": "svc-1"}},
            }

    image = FakeImage(["app-svc-1:1", "shared/image:1"])
    removed = []

    class Images:
        def list(self, all=True):
            return [image]

        def get(self, ref):
            if ref == image.id or ref in image.tags:
                return image
            from docker.errors import ImageNotFound
            raise ImageNotFound(ref)

        def remove(self, ref, force=False):
            assert force is False
            removed.append(ref)
            if ref in image.tags:
                image.tags.remove(ref)
                image.attrs["RepoTags"] = list(image.tags)
            else:
                if ref == image.id:
                    image.tags.clear()
                    image.attrs["RepoTags"] = []

    first_qs = MagicMock()
    first_qs.values_list.return_value = [(image.id, "app-svc-1:1")]
    second_qs = MagicMock()
    second_qs.exclude.return_value.values_list.return_value = []
    base_qs = MagicMock()
    base_qs.values_list.return_value = []
    artifact_manager = MagicMock()
    artifact_manager.filter.side_effect = [first_qs, second_qs]
    base_manager = MagicMock()
    base_manager.filter.return_value = base_qs
    deploy_manager = MagicMock()
    deploy_manager.exclude.return_value.exclude.return_value.values_list.return_value = []
    client = SimpleNamespace(
        containers=SimpleNamespace(list=MagicMock(return_value=[])),
        images=Images(),
    )
    service = SimpleNamespace(pk="svc-1", name="wordpress")

    with (
        patch("deploy.build_cache.BuildCacheArtifact.objects", artifact_manager),
        patch("deploy.models.BaseRuntimeImage.objects", base_manager),
        patch("deploy.models.Deploy.objects", deploy_manager),
        patch("deployments.core.manager.client_manager.get_docker_client", return_value=client),
    ):
        signals._cleanup_service_cache_images(service)

    assert removed == ["app-svc-1:1"]
    assert image.tags == ["shared/image:1"]


def test_service_cleanup_discovers_native_swarm_images_without_cache_rows():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from services import signals

    class FakeImage:
        id = "sha256:" + "c" * 64

        def __init__(self):
            self.tags = [
                "app-svc-2-wordpress:1.00",
                "app-svc-2-wordpress:1.00-r123456789abc",
            ]
            self.attrs = {
                "RepoTags": list(self.tags),
                "Size": 1024,
                "Config": {
                    "Labels": {
                        "io.passdeployer.service": "svc-2",
                        "io.passdeployer.deployment": "deploy-2",
                        "io.passdeployer.cache.role": "application",
                    }
                },
            }
            self.removed = False

    image = FakeImage()
    removed = []

    class Images:
        def list(self, all=True):
            return [image] if not image.removed else []

        def get(self, ref):
            if image.removed:
                from docker.errors import ImageNotFound
                raise ImageNotFound(ref)
            if ref == image.id or ref in image.tags:
                return image
            from docker.errors import ImageNotFound
            raise ImageNotFound(ref)

        def remove(self, ref, force=False):
            assert force is False
            removed.append(ref)
            if ref in image.tags:
                image.tags.remove(ref)
                image.attrs["RepoTags"] = list(image.tags)
            elif ref == image.id:
                image.removed = True

    empty_rows = MagicMock()
    empty_rows.values_list.return_value = []
    no_other_refs = MagicMock()
    no_other_refs.exclude.return_value.values_list.return_value = []
    no_base_images = MagicMock()
    no_base_images.values_list.return_value = []
    artifacts = MagicMock()
    artifacts.filter.side_effect = [empty_rows, no_other_refs]
    base_images = MagicMock()
    base_images.filter.return_value = no_base_images
    deploy_manager = MagicMock()
    deploy_manager.exclude.return_value.exclude.return_value.values_list.return_value = []
    client = SimpleNamespace(
        images=Images(),
        containers=SimpleNamespace(list=MagicMock(return_value=[])),
    )
    service = SimpleNamespace(pk="svc-2", name="wordpress")

    with (
        patch("deploy.build_cache.BuildCacheArtifact.objects", artifacts),
        patch("deploy.models.BaseRuntimeImage.objects", base_images),
        patch("deploy.models.Deploy.objects", deploy_manager),
        patch("deployments.core.manager.client_manager.get_docker_client", return_value=client),
    ):
        signals._cleanup_service_cache_images(service)

    assert removed == [
        "app-svc-2-wordpress:1.00",
        "app-svc-2-wordpress:1.00-r123456789abc",
        image.id,
    ]
    assert image.removed is True


def test_release_application_image_rejects_unknown_shared_reference_ownership():
    from types import SimpleNamespace
    from docker.errors import ImageNotFound
    from deploy.build_cache import release_application_image_references

    class Images:
        def get(self, ref):
            if ref == "sha256:" + "b" * 64:
                return SimpleNamespace(
                    id=ref,
                    tags=["foreign:1", "foreign:2"],
                    attrs={"RepoTags": ["foreign:1", "foreign:2"], "Config": {"Labels": {}}},
                )
            raise ImageNotFound(ref)

        def remove(self, ref, force=False):
            raise AssertionError("unknown shared references must not be removed")

    client = SimpleNamespace(images=Images())
    ok, detail = release_application_image_references(
        "sha256:" + "b" * 64,
        ["not-the-image:1"],
        owner_service_ids=("svc-1",),
        client=client,
    )

    assert ok is False
    assert "none could be proven" in detail


def test_service_cleanup_deletes_release_rows_before_protected_revisions():
    source = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")

    helper = source.split("def _cleanup_service_releases", 1)[1].split(
        "def cleanup_service_resources", 1
    )[0]
    cleanup = source.split("def cleanup_service_resources", 1)[1].split(
        "def _cleanup_service_cache_images", 1
    )[0]

    assert 'Release.objects.filter(service_id=service.pk)' in helper
    assert "release.delete()" in helper
    assert "_cleanup_service_releases(service)" in cleanup

def test_release_deletion_does_not_relax_revision_protection():
    from deploy.models import Release
    from services.models import ServiceRevision

    assert Release._meta.get_field("revision").remote_field.on_delete.__name__ == "PROTECT"
    assert ServiceRevision._meta.get_field("service").remote_field.on_delete.__name__ == "CASCADE"


def test_precleaned_service_delete_skips_duplicate_runtime_cleanup():
    source = (ROOT / "services" / "signals.py").read_text(encoding="utf-8")

    assert "def delete_service_row_after_cleanup(service: Service)" in source
    assert 'setattr(service, "_docker_cleanup_completed", True)' in source
    signal = source.split("@receiver(pre_delete, sender=Service)", 1)[1].split(
        "@receiver(pre_delete, sender=Volume)", 1
    )[0]
    assert 'getattr(instance, "_docker_cleanup_completed", False)' in signal

def test_remove_runtime_reclaims_versioned_owned_images_after_swarm_task_drain():
    common = (ROOT / "services" / "api" / "common.py").read_text(encoding="utf-8")
    purge = common.split("def _purge_service_runtime", 1)[1].split(
        "def _parse_deploy_config", 1
    )[0]

    assert "runtime.remove_service_group(service_id)" in purge
    assert "cleanup_result = _cleanup_service_cache_images(" in purge
    assert "image_repository=name" in purge
    assert "client.images.remove(ref, force=True)" not in purge
    assert purge.index("runtime.remove_service_group(service_id)") < purge.index(
        "cleanup_result = _cleanup_service_cache_images("
    )



def test_remove_runtime_fences_stop_intent_before_deleting_runtime_images():
    common = (ROOT / "services" / "api" / "common.py").read_text(encoding="utf-8")
    purge = common.split("def _purge_service_runtime(", 1)[1].split(
        "def _purge_service_runtime_resources", 1
    )[0]
    resources = common.split("def _purge_service_runtime_resources", 1)[1].split(
        "def _parse_deploy_config", 1
    )[0]

    assert "with acquire_service_deployment_lock(service_id, timeout_seconds=10.0)" in purge
    assert 'bump_lifecycle(service.pk, desired_state="stopped")' in purge
    assert "SERVICE_STATUS_CHOICES.STOPPING" in purge
    assert purge.index("bump_lifecycle(") < purge.index("StateManager.transition_service(")
    assert purge.index("StateManager.transition_service(") < purge.index(
        "_purge_service_runtime_resources(service)"
    )
    assert "SERVICE_STATUS_CHOICES.STOPPED" in purge
    assert "SERVICE_STATUS_CHOICES.FAILED" in purge
    assert "expected_lifecycle_generation=generation" in purge

    assert "runtime.remove_service_group(service_id)" in resources
    assert "cleanup_result = _cleanup_service_cache_images(" in resources
    assert resources.index("runtime.remove_service_group(service_id)") < resources.index(
        "cleanup_result = _cleanup_service_cache_images("
    )


def test_runtime_purge_endpoints_return_conflict_when_lifecycle_lock_is_held():
    admin = (ROOT / "services" / "api" / "admin_services.py").read_text(encoding="utf-8")
    user = (ROOT / "services" / "api" / "volume_files.py").read_text(encoding="utf-8")

    assert "except DeploymentLockError as exc" in admin
    assert "except DeploymentLockError as exc" in user
    assert admin.count("HTTP_409_CONFLICT") >= 1
    assert user.count("HTTP_409_CONFLICT") >= 1

def test_force_rebuild_teardown_releases_previous_service_application_images():
    source = (ROOT / "services" / "lifecycle" / "rebuild.py").read_text(encoding="utf-8")
    teardown = source.split("def fence_and_teardown_service_runtime", 1)[1].split(
        "def record_force_rebuild_teardown_failure", 1
    )[0]

    assert "SwarmRuntime().remove_service_group(service_id)" in teardown
    assert "from services.signals import _cleanup_service_cache_images" in teardown
    assert "_cleanup_service_cache_images(" in teardown
    assert "image_repository=service_name" in teardown
    assert teardown.index("remove_service_group") < teardown.index("_cleanup_service_cache_images(")


def test_stop_runtime_journal_imports_django_timezone():
    source = (ROOT / "deployments" / "celery" / "services" / "stop_service.py").read_text(encoding="utf-8")
    assert "from django.utils import timezone" in source


def test_remove_runtime_waits_for_swarm_removal_and_verifies_convergence():
    source = (ROOT / "services" / "api" / "common.py").read_text(encoding="utf-8")
    purge = source.split("def _purge_service_runtime", 1)[1].split(
        "def _parse_deploy_config", 1
    )[0]
    assert "runtime.remove_service_group(service_id)" in purge
    assert "remaining_names = runtime.service_names_for_service(service_id)" in purge
    assert "client.containers.get(name)" in purge


def test_force_rebuild_intent_reaches_no_cache_image_build():
    runtime_api = (ROOT / "services" / "api" / "runtime.py").read_text(encoding="utf-8")
    admin_api = (ROOT / "services" / "api" / "admin_services.py").read_text(encoding="utf-8")
    task_source = (ROOT / "deployments" / "celery" / "tasks.py").read_text(encoding="utf-8")
    deploy_source = (ROOT / "deployments" / "celery" / "services" / "deploy_service.py").read_text(encoding="utf-8")
    image_source = (ROOT / "deployments" / "core" / "manager" / "image_manager.py").read_text(encoding="utf-8")

    assert 'kwargs={"force_rebuild": True} if force_rebuild and not is_db else {}' in runtime_api
    assert 'kwargs={"force_rebuild": True} if force_rebuild else {}' in admin_api
    assert "def deploy(self, deploy_id, force_rebuild=False)" in task_source
    assert "force_rebuild=bool(force_rebuild)" in task_source
    assert "build_options[\"no_cache\"] = True" in deploy_source
    assert "previous_application_image_id" in image_source
    assert "self.client.images.remove(" in image_source
    assert "previous_application_image_id," in image_source
    assert "force=False" in image_source


def test_legacy_unlabelled_service_repository_image_is_released_without_force():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from services import signals

    class FakeImage:
        id = "sha256:" + "d" * 64

        def __init__(self):
            self.tags = ["app-svc-legacy:1.00-rabc", "shared/repository:1"]
            self.attrs = {
                "RepoTags": list(self.tags),
                "Config": {"Labels": {}},
            }

    image = FakeImage()
    removed = []

    class Images:
        def list(self, all=True):
            return [image]

        def get(self, ref):
            if ref == image.id or ref in image.tags:
                return image
            from docker.errors import ImageNotFound
            raise ImageNotFound(ref)

        def remove(self, ref, force=False):
            assert force is False
            removed.append(ref)
            if ref in image.tags:
                image.tags.remove(ref)
                image.attrs["RepoTags"] = list(image.tags)

    empty_rows = MagicMock()
    empty_rows.values_list.return_value = []
    no_other_refs = MagicMock()
    no_other_refs.exclude.return_value.values_list.return_value = []
    no_base_images = MagicMock()
    no_base_images.values_list.return_value = []
    artifact_manager = MagicMock()
    artifact_manager.filter.side_effect = [empty_rows, no_other_refs]
    base_manager = MagicMock()
    base_manager.filter.return_value = no_base_images
    deploy_manager = MagicMock()
    deploy_manager.exclude.return_value.exclude.return_value.values_list.return_value = []

    client = SimpleNamespace(
        images=Images(),
        containers=SimpleNamespace(list=MagicMock(return_value=[])),
    )
    service = SimpleNamespace(pk="svc-legacy", name="legacy")

    with (
        patch("deploy.build_cache.BuildCacheArtifact.objects", artifact_manager),
        patch("deploy.models.BaseRuntimeImage.objects", base_manager),
        patch("deploy.models.Deploy.objects", deploy_manager),
        patch("deployments.core.manager.client_manager.get_docker_client", return_value=client),
        patch.object(signals, "swarm_enabled", return_value=False),
    ):
        result = signals._cleanup_service_cache_images(
            service,
            image_repository="app-svc-legacy",
        )

    assert removed == ["app-svc-legacy:1.00-rabc"]
    assert image.tags == ["shared/repository:1"]
    assert result["removed"] == 1



def test_database_runtime_purge_uses_dbdeployer_owner_validation():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from docker.errors import NotFound
    from services.api import common

    service = SimpleNamespace(
        pk="db-service-123",
        plan=SimpleNamespace(platform="mysql"),
        get_docker_service_name=lambda: "db-db-service-123",
    )
    client = SimpleNamespace(
        containers=SimpleNamespace(get=Mock(side_effect=NotFound("already removed"))),
    )

    class ClientProvider:
        def __call__(self):
            return client

    db_remove = Mock(return_value=True)
    with (
        patch.object(common, "swarm_enabled", return_value=False),
        patch.object(common, "Client", return_value=ClientProvider()),
        patch.object(common, "DBDeployer") as db_deployer,
        patch("services.signals._cleanup_service_cache_images", return_value={}),
    ):
        db_deployer.return_value.remove = db_remove
        report = common._purge_service_runtime_resources(service)

    db_remove.assert_called_once_with(
        "db-db-service-123",
        service_id="db-service-123",
    )
    assert report["runtime_converged"] is True
    assert report["container"] == "removed"



def test_service_signals_are_thin_compatibility_wrappers():
    signals = (ROOT / "services" / "signals.py").read_text(encoding="utf-8")
    service_cleanup = (ROOT / "services" / "cleanup" / "service.py").read_text(encoding="utf-8")
    resource_cleanup = (ROOT / "services" / "cleanup" / "resources.py").read_text(encoding="utf-8")

    assert "def cleanup_service_resources(" not in signals
    assert "def _cleanup_service_cache_images(" not in signals
    assert "def _cleanup_service_volumes(" not in signals
    assert "def _cleanup_service_releases(" not in signals
    assert "cleanup_service_resources" in signals
    assert "def cleanup_service_resources(" in service_cleanup
    assert "def _cleanup_service_cache_images(" in service_cleanup
    assert "def _cleanup_service_volumes(" in service_cleanup
    assert "def _cleanup_service_releases(" in service_cleanup
    assert "def _cleanup_volume_on_delete(" in resource_cleanup
    assert "def _cleanup_network_on_delete(" in resource_cleanup
    assert "def _cleanup_revision_artifact_on_delete(" in resource_cleanup
    assert "@receiver(pre_delete, sender=Service)" in signals
    assert "@receiver(pre_delete, sender=Volume)" in signals
    assert "@receiver(post_delete, sender=PrivateNetwork)" in signals
    assert "@receiver(pre_delete, sender=ServiceRevision)" in signals
    assert "@receiver(post_delete, sender=Service)" in signals
