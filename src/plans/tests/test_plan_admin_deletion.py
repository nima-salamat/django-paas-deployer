from __future__ import annotations

from django.test import TestCase
from rest_framework.test import APIClient

from plans.models import Plan
from services.models import Service
from users.models import Rule, User


class PlanAdminDeletionSafetyTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.manager = User.objects.create_user(
            username="plan-delete-manager",
            email="plan-delete-manager@example.test",
            password="password123",
            is_staff=True,
        )
        Rule.objects.create(user=self.manager, rules=["plans.manage"])
        self.client.force_authenticate(user=self.manager)
        self.plan = Plan.objects.create(
            name="Bronze",
            platform="python",
            plan_type="APP",
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=100,
            storage_type="HDD",
        )
        self.service = Service.objects.create(
            name="plan-delete-protected-service",
            user=self.manager,
            plan=self.plan,
            source_kind=Service.SourceKind.ARCHIVE,
        )

    def test_assigned_plan_cannot_be_deleted_with_cascading_service_loss(self):
        response = self.client.delete(f"/plans/admin/plans/{self.plan.pk}/")

        self.assertEqual(response.status_code, 409)
        self.assertTrue(Plan.objects.filter(pk=self.plan.pk).exists())
        self.assertTrue(Service.objects.filter(pk=self.service.pk).exists())
