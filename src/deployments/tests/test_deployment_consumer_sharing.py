from __future__ import annotations

from asgiref.sync import async_to_sync
from django.test import TestCase

from deploy.models import Deploy
from deployments.consumers import DeploymentConsumer, _user_can_view_deploy_events
from plans.models import Plan
from services.models import Service, ServiceShare
from users.models import User


class DeploymentConsumerShareAuthorizationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="deploy-ws-owner",
            email="deploy-ws-owner@example.test",
            password="password123",
        )
        self.recipient = User.objects.create_user(
            username="deploy-ws-recipient",
            email="deploy-ws-recipient@example.test",
            password="password123",
        )
        self.outsider = User.objects.create_user(
            username="deploy-ws-outsider",
            email="deploy-ws-outsider@example.test",
            password="password123",
        )
        self.superuser = User.objects.create_superuser(
            username="deploy-ws-root",
            email="deploy-ws-root@example.test",
            password="password123",
        )
        self.plan = Plan.objects.create(
            name="Deploy websocket plan",
            platform="docker",
            plan_type="APP",
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=1,
            storage_type="SSD",
        )
        self.service = Service.objects.create(
            name="deploy-websocket-service",
            user=self.owner,
            plan=self.plan,
        )
        self.deploy = Deploy.objects.create(
            name="deploy-websocket-release",
            service=self.service,
        )

    def test_owner_and_superuser_can_subscribe(self):
        self.assertTrue(_user_can_view_deploy_events(self.owner, self.deploy))
        self.assertTrue(_user_can_view_deploy_events(self.superuser, self.deploy))

    def test_shared_recipient_can_subscribe_with_deploy_log_permission(self):
        ServiceShare.objects.create(
            service=self.service,
            target_user=self.recipient,
            shared_by=self.owner,
            rules={
                "can_view": True,
                "can_view_deploy_logs": True,
            },
        )

        self.assertTrue(_user_can_view_deploy_events(self.recipient, self.deploy))

    def test_shared_recipient_without_deploy_log_permission_is_denied(self):
        ServiceShare.objects.create(
            service=self.service,
            target_user=self.recipient,
            shared_by=self.owner,
            rules={
                "can_view": True,
                "can_view_logs": True,
                "can_view_deploy_logs": False,
            },
        )

        self.assertFalse(_user_can_view_deploy_events(self.recipient, self.deploy))
        self.assertFalse(_user_can_view_deploy_events(self.outsider, self.deploy))

    def test_revoking_share_removes_access_from_an_existing_connection_check(self):
        share = ServiceShare.objects.create(
            service=self.service,
            target_user=self.recipient,
            shared_by=self.owner,
            rules={"can_view": True, "can_view_deploy_logs": True},
        )
        consumer = object.__new__(DeploymentConsumer)
        consumer.user_id = self.recipient.pk
        consumer.deploy_id = str(self.deploy.pk)

        self.assertTrue(async_to_sync(consumer._is_still_authorized)())

        share.is_active = False
        share.save(update_fields=["is_active", "updated_at"])

        self.assertFalse(async_to_sync(consumer._is_still_authorized)())

    def test_inactive_users_cannot_view_deploy_events_even_as_owners(self):
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])

        self.assertFalse(_user_can_view_deploy_events(self.owner, self.deploy))
