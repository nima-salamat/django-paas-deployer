from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from core.global_settings.config import NameChoices, PlanTypeChoices, StorageTypeChoices
from deploy.models import Deploy, DeploymentStatusChoices
from plans.models import Plan
from services.models import (
    Service,
    PrivateNetwork,
    ServiceEndpoint,
    ServiceEnvironmentVariable,
    ServiceProcess,
    ServiceRevision,
    ServiceSecret,
    ServiceShare,
    ShellSession,
    Volume,
    DatabaseResource,
    DatabaseCredential,
    ServiceDatabaseBinding,
)
from users.models import User


class ServiceUserDeletionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="service-delete",
            email="service-delete@example.invalid",
        )
        self.target_user = User.objects.create_user(
            username="share-target",
            email="share-target@example.invalid",
        )
        self.plan = Plan.objects.create(
            name=NameChoices.BRONZE,
            platform="docker",
            plan_type=PlanTypeChoices.APP,
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=0,
            storage_type=StorageTypeChoices.SSD,
        )
        self.network = PrivateNetwork.objects.create(
            user=self.user,
            name="service-delete-network",
        )
        self.service = Service.objects.create(
            name="service-delete",
            user=self.user,
            plan=self.plan,
            network=self.network,
        )

    def test_service_owned_state_cascades_and_runtime_cleanup_signal_runs(self):
        process = ServiceProcess.objects.create(service=self.service, name="web")
        endpoint = ServiceEndpoint.objects.create(
            service=self.service,
            name="web",
            target_port=8000,
        )
        env = ServiceEnvironmentVariable.objects.create(
            service=self.service,
            key="APP_MODE",
            value="test",
        )
        secret = ServiceSecret.objects.create(
            service=self.service,
            key="APP_SECRET",
        )
        revision = ServiceRevision.objects.create(
            service=self.service,
            revision_number=1,
            config_snapshot={},
            process_snapshot=[],
            secret_keys=[],
        )
        share = ServiceShare.objects.create(
            service=self.service,
            target_user=self.target_user,
            shared_by=self.user,
            rules={"can_view": True},
        )
        shell = ShellSession.objects.create(
            service=self.service,
            user=self.user,
            token_hash="s" * 64,
            platform="docker",
            expires_at=timezone.now() + timedelta(days=3650),
        )

        with patch("services.signals.Container.exists", return_value=False), \
             patch("services.signals.Image.remove_by_name"), \
             patch("services.signals._cleanup_service_cache_images"), \
             patch("services.signals._cleanup_service_log_records"):
            self.user.delete()

        self.assertFalse(Service.objects.filter(pk=self.service.pk).exists())
        self.assertFalse(ServiceProcess.objects.filter(pk=process.pk).exists())
        self.assertFalse(ServiceEndpoint.objects.filter(pk=endpoint.pk).exists())
        self.assertFalse(ServiceEnvironmentVariable.objects.filter(pk=env.pk).exists())
        self.assertFalse(ServiceSecret.objects.filter(pk=secret.pk).exists())
        self.assertFalse(ServiceRevision.objects.filter(pk=revision.pk).exists())
        self.assertFalse(ServiceShare.objects.filter(pk=share.pk).exists())
        self.assertFalse(ShellSession.objects.filter(pk=shell.pk).exists())
        self.target_user.refresh_from_db()
        self.assertTrue(User.objects.filter(pk=self.target_user.pk).exists())

    def test_service_cleanup_uses_container_adapter_remove_contract(self):
        from services.signals import cleanup_service_resources

        container = Mock()
        container.exists.return_value = True
        container.is_running.return_value = False
        container.client.containers.get.return_value.labels = {
            "managed-by": "django-paas-deployer",
            "service.id": str(self.service.pk),
        }

        with patch("services.signals.Container", return_value=container), \
             patch("services.signals.swarm_enabled", return_value=False), \
             patch("services.signals._cancel_active_deployments_for_service"), \
             patch("services.signals._cleanup_service_cache_images"), \
             patch("services.signals._cleanup_service_volumes"), \
             patch("services.signals._cleanup_service_releases"):
            cleanup_service_resources(self.service)

        container.remove.assert_called_once_with()

    def test_pending_and_running_deployments_receive_cancellation_before_service_cleanup(self):
        pending = Deploy.objects.create(
            name="pending-delete",
            service=self.service,
            version=1.0,
            status=DeploymentStatusChoices.PENDING,
        )
        running = Deploy.objects.create(
            name="running-delete",
            service=self.service,
            version=2.0,
            status=DeploymentStatusChoices.RUNNING,
        )

        from services.signals import _cancel_active_deployments_for_service

        _cancel_active_deployments_for_service(self.service)

        pending.refresh_from_db()
        running.refresh_from_db()
        self.assertEqual(pending.status, DeploymentStatusChoices.CANCELLED)
        self.assertTrue(running.cancel_requested)

    def test_service_cleanup_does_not_delete_volume_when_runtime_cleanup_fails(self):
        volume = Volume.objects.create(
            name="delete-safe-volume",
            user=self.user,
            service=self.service,
            size_mb=256,
        )

        from services.signals import delete_deploy_before_delete_service

        with patch("services.signals._cancel_active_deployments_for_service"), \
             patch("services.signals.swarm_enabled", return_value=True), \
             patch("services.signals.SwarmRuntime") as swarm_cls:
            swarm_cls.return_value.remove_service_group.side_effect = RuntimeError(
                "runtime failure"
            )
            with self.assertRaises(RuntimeError):
                delete_deploy_before_delete_service(Service, self.service)

        self.assertTrue(Volume.objects.filter(pk=volume.pk).exists())

    def test_database_resource_children_are_removed_with_user_but_no_unrelated_service(self):
        database = DatabaseResource.objects.create(
            owner=self.user,
            name="owned-db",
            engine=DatabaseResource.Engine.POSTGRESQL,
            status="ready",
        )
        credential = DatabaseCredential.objects.create(
            database=database,
            username="app",
            password_ciphertext="cipher",
        )
        binding = ServiceDatabaseBinding.objects.create(
            service=self.service,
            database=database,
            alias="default",
        )

        with patch("services.signals.Container.exists", return_value=False), \
             patch("services.signals.Image.remove_by_name"), \
             patch("services.signals._cleanup_service_cache_images"), \
             patch("services.signals._cleanup_service_log_records"):
            self.user.delete()

        self.assertFalse(DatabaseResource.objects.filter(pk=database.pk).exists())
        self.assertFalse(DatabaseCredential.objects.filter(pk=credential.pk).exists())
        self.assertFalse(ServiceDatabaseBinding.objects.filter(pk=binding.pk).exists())

    def test_database_service_deletion_uses_db_deployer(self):
        from deployments.core.db_deployer import DB_PLATFORMS
        from services.signals import delete_deploy_before_delete_service

        db_plan = Plan.objects.create(
            name=NameChoices.SILVER,
            platform=sorted(DB_PLATFORMS)[0],
            plan_type=PlanTypeChoices.DB,
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=0,
            storage_type=StorageTypeChoices.SSD,
        )
        service = Service.objects.create(
            name="database-delete-service",
            user=self.user,
            plan=db_plan,
            network=self.network,
        )

        with patch("services.signals._cancel_active_deployments_for_service"), \
             patch("deployments.core.db_deployer.DBDeployer") as db_deployer_cls, \
             patch("services.signals.Container.exists", return_value=False), \
             patch("services.signals._cleanup_service_cache_images"), \
             patch("services.signals._cleanup_service_volumes"), \
             patch("services.signals._cleanup_service_log_records"):
            delete_deploy_before_delete_service(Service, service)

        db_deployer_cls.return_value.remove.assert_called_once_with(
            service.get_docker_service_name(),
            service_id=str(service.pk),
        )

    def test_cascading_user_delete_removes_private_network_after_services(self):
        from unittest.mock import patch
        from services.models import PrivateNetwork

        network_id = self.network.pk
        self.assertTrue(Service.objects.filter(network_id=network_id).exists())

        with patch("services.signals.Container.exists", return_value=False), \
             patch("services.signals.Image.remove_by_name"), \
             patch("services.signals._cleanup_service_cache_images"), \
             patch("services.signals._cleanup_service_log_records"), \
             patch("services.signals._cleanup_service_volumes"), \
             patch("services.signals._cleanup_service_releases"), \
             patch("services.signals.Network.network_exists", return_value=False):
            self.user.delete()

        self.assertFalse(Service.objects.filter(network_id=network_id).exists())
        self.assertFalse(PrivateNetwork.objects.filter(pk=network_id).exists())

    def test_private_network_delete_is_blocked_by_primary_service_reference(self):
        from services.models import PrivateNetwork
        from services.signals import cleanup_network_on_delete

        network = PrivateNetwork.objects.create(user=self.user, name="attached-network")
        self.service.network = network
        self.service.save(update_fields=["network", "updated_at"])

        with self.assertRaises(RuntimeError):
            cleanup_network_on_delete(PrivateNetwork, network)

    def test_service_network_fk_restricts_direct_network_delete(self):
        from django.db.models.deletion import RESTRICT
        from services.models import PrivateNetwork

        self.assertIs(
            Service._meta.get_field("network").remote_field.on_delete,
            RESTRICT,
        )
        network = PrivateNetwork.objects.create(
            user=self.user,
            name="restricted-network",
        )
        self.service.network = network
        self.service.save(update_fields=["network", "updated_at"])

        with self.assertRaises(Exception):
            network.delete()

    def test_deleting_share_recipient_removes_share_but_preserves_owner_service(self):
        share = ServiceShare.objects.create(
            service=self.service,
            target_user=self.target_user,
            shared_by=self.user,
            rules={"can_view": True},
        )

        self.target_user.delete()

        self.assertFalse(ServiceShare.objects.filter(pk=share.pk).exists())
        self.assertTrue(Service.objects.filter(pk=self.service.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

