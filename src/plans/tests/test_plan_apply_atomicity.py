from __future__ import annotations

from django.test import TestCase
from rest_framework.test import APIClient

from plans.models import Plan
from services.models import Service
from users.models import User


class PlanApplyAtomicityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="plan-owner",
            email="plan-owner@example.test",
            password="password123",
        )
        self.client.force_authenticate(user=self.user)
        self.current_plan = self.make_plan("python", name="Bronze")
        self.new_plan = self.make_plan("python", name="Silver")
        self.service = Service.objects.create(
            name="atomic-plan-service",
            user=self.user,
            plan=self.current_plan,
            source_kind=Service.SourceKind.ARCHIVE,
        )

    def make_plan(self, platform, name):
        return Plan.objects.create(
            name=name,
            platform=platform,
            plan_type="APP",
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=100,
            storage_type="HDD",
        )

    def apply_plan(self, plan, payload):
        return self.client.post(
            f"/plans/plans/{plan.pk}/apply/",
            payload,
            format="json",
        )

    def test_failed_immediate_apply_does_not_persist_plan_change(self):
        response = self.apply_plan(
            self.new_plan,
            {
                "target_type": "service",
                "target_id": str(self.service.pk),
                "applyImmediately": True,
            },
        )
        self.assertEqual(response.status_code, 409)
        self.service.refresh_from_db()
        self.assertEqual(self.service.plan_id, self.current_plan.pk)

    def test_string_false_does_not_trigger_immediate_redeploy(self):
        response = self.apply_plan(
            self.new_plan,
            {
                "target_type": "service",
                "target_id": str(self.service.pk),
                "applyImmediately": "false",
            },
        )
        self.assertEqual(response.status_code, 202)
        self.service.refresh_from_db()
        self.assertEqual(self.service.plan_id, self.new_plan.pk)

    def test_catalog_managed_service_rejects_direct_plan_mutation(self):
        catalog_service = Service.objects.create(
            name="catalog-plan-service",
            user=self.user,
            plan=self.current_plan,
            source_kind=Service.SourceKind.CATALOG,
        )
        response = self.apply_plan(
            self.new_plan,
            {
                "target_type": "service",
                "target_id": str(catalog_service.pk),
                "applyImmediately": False,
            },
        )
        self.assertEqual(response.status_code, 409)
        catalog_service.refresh_from_db()
        self.assertEqual(catalog_service.plan_id, self.current_plan.pk)

    def test_plan_platform_mismatch_is_rejected_without_mutation(self):
        other_platform_plan = self.make_plan("docker", name="Docker Bronze")
        response = self.apply_plan(
            other_platform_plan,
            {
                "target_type": "service",
                "target_id": str(self.service.pk),
                "applyImmediately": False,
            },
        )
        self.assertEqual(response.status_code, 409)
        self.service.refresh_from_db()
        self.assertEqual(self.service.plan_id, self.current_plan.pk)
