from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from plans.models import Plan
from services.api.runtime import restart_service_apiview, start_service_apiview
from services.api.configuration import (
    ServiceConfigurationAPIView,
    ServiceRevisionRollbackAPIView,
)
from services.models import PrivateNetwork, Service


User = get_user_model()


class ServiceBillingStartGuardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="billing-api-owner",
            email="billing-api-owner@example.invalid",
            password="password123",
        )
        self.user.balance = Decimal("0.000")
        self.user.save(update_fields=["balance"])
        self.plan = Plan.objects.create(
            name="Bronze",
            platform="docker",
            plan_type="APP",
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=10,
            storage_type="SSD",
        )
        self.network = PrivateNetwork.objects.create(
            user=self.user,
            name="billing-api-network",
        )
        self.service = Service.objects.create(
            name="billing-api-service",
            user=self.user,
            plan=self.plan,
            network=self.network,
        )
        self.factory = APIRequestFactory()

    def _post(self, view, path):
        request = self.factory.post(
            path,
            {"service_id": str(self.service.pk)},
            format="json",
        )
        force_authenticate(request, user=self.user)
        return view(request)

    def test_configuration_cannot_set_running_desired_state_without_credit(self):
        generation = self.service.lifecycle_generation
        request = self.factory.patch(
            f"/api/services/service/{self.service.pk}/configuration/",
            {"desired_state": "running"},
            format="json",
        )
        force_authenticate(request, user=self.user)

        response = ServiceConfigurationAPIView.as_view()(
            request,
            service_id=self.service.pk,
        )

        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.data["code"], "INSUFFICIENT_BALANCE")
        self.service.refresh_from_db()
        self.assertEqual(self.service.desired_state, "stopped")
        self.assertEqual(self.service.lifecycle_generation, generation)

    def test_service_revision_rollback_is_rejected_without_credit(self):
        import uuid

        request = self.factory.post(
            f"/api/services/service/{self.service.pk}/revisions/{uuid.uuid4()}/rollback/",
            {},
            format="json",
        )
        force_authenticate(request, user=self.user)

        response = ServiceRevisionRollbackAPIView.as_view()(
            request,
            service_id=self.service.pk,
            revision_id=uuid.uuid4(),
        )

        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.data["code"], "INSUFFICIENT_BALANCE")
        self.service.refresh_from_db()
        self.assertEqual(self.service.status, "stopped")
        self.assertEqual(self.service.desired_state, "stopped")

    def test_paid_service_start_is_rejected_when_credit_is_zero(self):
        response = self._post(start_service_apiview, "/api/services/start_service/")

        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.data["code"], "INSUFFICIENT_BALANCE")
        self.service.refresh_from_db()
        self.assertEqual(self.service.status, "stopped")
        self.assertEqual(self.service.desired_state, "stopped")

    def test_paid_service_restart_is_rejected_when_credit_is_zero(self):
        self.service.status = "running"
        self.service.desired_state = "running"
        self.service.save(update_fields=["status", "desired_state"])

        response = self._post(restart_service_apiview, "/api/services/restart_service/")

        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.data["code"], "INSUFFICIENT_BALANCE")
        self.service.refresh_from_db()
        self.assertEqual(self.service.status, "running")
        self.assertEqual(self.service.desired_state, "running")
