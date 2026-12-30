from __future__ import annotations

from django.test import TestCase
from rest_framework.test import APIClient
from unittest.mock import patch

from deploy.models import Deploy, DeploymentStatusChoices
from plans.models import Plan
from services.models import Service, ServiceRevision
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

    def test_immediate_plan_apply_queues_a_fenced_deployment(self):
        self.user.balance = 1000
        self.user.save(update_fields=["balance"])
        deploy = Deploy.objects.create(
            name="active-revision",
            service=self.service,
            status=DeploymentStatusChoices.SUCCEEDED,
            config={"platform": "python"},
        )
        revision = ServiceRevision.objects.create(
            service=self.service,
            revision_number=1,
            state=ServiceRevision.State.ACTIVE,
            source_deploy=deploy,
            config_snapshot={},
        )
        deploy.revision = revision
        deploy.save(update_fields=["revision"])
        self.service.active_revision = revision
        self.service.save(update_fields=["active_revision"])

        with patch("deployments.celery.tasks.deploy.apply_async") as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.apply_plan(
                    self.new_plan,
                    {
                        "target_type": "service",
                        "target_id": str(self.service.pk),
                        "applyImmediately": True,
                    },
                )

        self.assertEqual(response.status_code, 202, response.data)
        self.service.refresh_from_db()
        deploy.refresh_from_db()
        task_id = response.data["task_id"]

        self.assertEqual(self.service.plan_id, self.new_plan.pk)
        self.assertEqual(self.service.status, "queued")
        self.assertEqual(self.service.desired_state, "running")
        self.assertEqual(self.service.task_id, task_id)
        self.assertEqual(deploy.status, DeploymentStatusChoices.PENDING)
        self.assertEqual(deploy.execution_task_id, task_id)
        self.assertEqual(
            deploy.expected_lifecycle_generation,
            self.service.lifecycle_generation,
        )
        self.assertEqual(
            deploy.expected_active_revision_id,
            str(revision.pk),
        )
        apply_async.assert_called_once_with(
            args=[str(deploy.pk)],
            task_id=task_id,
        )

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
