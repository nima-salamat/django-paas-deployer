from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from app_catalog.models import ApplicationInstanceService
from core.global_settings.config import SERVICE_STATUS_CHOICES
from deploy.models import Deploy, DeploymentStatusChoices, Release
from plans.models import Plan
from services.models import PrivateNetwork, Service, ServiceRevision, ServiceShare


User = get_user_model()


class DeploymentSelectionAndStartAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            username="selection-owner",
            email="selection-owner@example.invalid",
            password="password123",
        )
        self.owner.balance = Decimal("10.000")
        self.owner.save(update_fields=["balance"])
        self.other = User.objects.create_user(
            username="selection-other",
            email="selection-other@example.invalid",
            password="password123",
        )
        self.plan = Plan.objects.create(
            name="Selection Bronze",
            platform="docker",
            plan_type="APP",
            max_cpu=1,
            max_ram=512,
            max_storage=10,
            price_per_hour=1,
            storage_type="SSD",
        )
        self.network = PrivateNetwork.objects.create(
            user=self.owner,
            name="selection-network",
        )
        self.service = Service.objects.create(
            name="selection-service",
            user=self.owner,
            plan=self.plan,
            network=self.network,
        )
        self.active_deploy = Deploy.objects.create(
            name="active-release",
            service=self.service,
            created_by=self.owner,
            config={"platform": "docker"},
            status=DeploymentStatusChoices.SUCCEEDED,
            stage="ready",
            progress=100,
        )
        self.active_revision = ServiceRevision.objects.create(
            service=self.service,
            revision_number=1,
            state=ServiceRevision.State.ACTIVE,
            source_deploy=self.active_deploy,
        )
        self.active_deploy.revision = self.active_revision
        self.active_deploy.save(update_fields=["revision"])

        self.candidate = Deploy.objects.create(
            name="historical-release",
            service=self.service,
            created_by=self.owner,
            config={"platform": "docker"},
            status=DeploymentStatusChoices.SUCCEEDED,
            stage="ready",
            progress=100,
            status_message="Previously built release.",
            execution_task_id="historical-task-owner",
        )
        self.candidate_revision = ServiceRevision.objects.create(
            service=self.service,
            revision_number=2,
            source_deploy=self.candidate,
        )
        self.candidate.revision = self.candidate_revision
        self.candidate.save(update_fields=["revision"])

        self.now = timezone.now()
        self.service.active_revision = self.active_revision
        self.service.selected_deploy = self.active_deploy
        self.service.status = SERVICE_STATUS_CHOICES.RUNNING
        self.service.desired_state = "running"
        self.service.lifecycle_generation = 7
        self.service.task_id = "active-runtime-task"
        self.service.deploy_started = self.now
        self.service.save(update_fields=[
            "active_revision",
            "selected_deploy",
            "status",
            "desired_state",
            "lifecycle_generation",
            "task_id",
            "deploy_started",
        ])
        self.client.force_authenticate(user=self.owner)

    def select(self, user=None, service=None, deploy=None):
        if user is not None:
            self.client.force_authenticate(user=user)
        return self.client.post(
            "/deploy/set_deploy/",
            {
                "service_id": str((service or self.service).pk),
                "deploy_id": str((deploy or self.candidate).pk),
            },
            format="json",
        )

    def start(self, deploy=None):
        return self.client.post(
            f"/deploy/{(deploy or self.candidate).pk}/start/",
            {},
            format="json",
        )

    def test_delete_stopped_service_removes_protected_releases_before_revision_cascade(self):
        Service.objects.filter(pk=self.service.pk).update(
            status=SERVICE_STATUS_CHOICES.STOPPED,
            desired_state="stopped",
        )
        first = Release.objects.create(
            service=self.service,
            revision=self.active_revision,
            identity_fingerprint="a" * 64,
        )
        second = Release.objects.create(
            service=self.service,
            revision=self.candidate_revision,
            identity_fingerprint="b" * 64,
        )

        with (
            patch("services.signals._cancel_active_deployments_for_service"),
            patch("services.signals._cleanup_service_cache_images"),
            patch("services.signals._cleanup_service_volumes"),
            patch("services.signals.Container") as container_class,
        ):
            container_class.return_value.exists.return_value = False
            response = self.client.delete(f"/services/service/{self.service.pk}/")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(Service.objects.filter(pk=self.service.pk).exists())
        self.assertFalse(
            Release.objects.filter(pk__in=(first.pk, second.pk)).exists()
        )
        self.assertFalse(
            ServiceRevision.objects.filter(
                pk__in=(self.active_revision.pk, self.candidate_revision.pk)
            ).exists()
        )

    def test_selecting_historical_deploy_is_acknowledged_without_runtime_mutation(self):
        service_before = Service.objects.get(pk=self.service.pk)
        deploy_before = Deploy.objects.get(pk=self.candidate.pk)

        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
            patch("deploy.apis._queue_deploy_start") as queue_start,
            patch("core.app_cache.invalidate_all_services") as invalidate_cache,
        ):
            response = self.select()

        invalidate_cache.assert_called_once()

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["candidate_deploy"], str(self.candidate.pk))
        self.assertTrue(response.json()["selection_persisted"])
        # The legacy selected_deploy key consistently denotes the active
        # revision projection; candidate_deploy is the pending UI selection.
        self.assertEqual(response.json()["selected_deploy"], str(self.active_deploy.pk))
        app_task.assert_not_called()
        db_task.assert_not_called()
        queue_start.assert_not_called()

        service_after = Service.objects.get(pk=self.service.pk)
        self.assertEqual(service_after.status, service_before.status)
        self.assertEqual(service_after.desired_state, service_before.desired_state)
        self.assertEqual(service_after.lifecycle_generation, service_before.lifecycle_generation)
        self.assertEqual(service_after.task_id, service_before.task_id)
        self.assertEqual(service_after.deploy_started, service_before.deploy_started)
        self.assertEqual(service_after.active_revision_id, self.active_revision.pk)
        self.assertEqual(service_after.selected_deploy_id, self.active_deploy.pk)
        self.assertEqual(service_after.candidate_deploy_id, self.candidate.pk)

        detail = self.client.get(f"/services/service/{self.service.pk}/")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["candidate_deploy"], str(self.candidate.pk))
        self.assertEqual(detail.json()["selected_deploy"], str(self.active_deploy.pk))

        deploy_list = self.client.get(f"/deploy/?service_id={self.service.pk}")
        self.assertEqual(deploy_list.status_code, 200, deploy_list.content)
        listed = {str(item["id"]): item for item in deploy_list.json()["results"]}
        self.assertTrue(listed[str(self.candidate.pk)]["is_candidate"])
        self.assertFalse(listed[str(self.active_deploy.pk)]["is_candidate"])

        deploy_after = Deploy.objects.get(pk=self.candidate.pk)
        for field in ("status", "stage", "progress", "status_message", "execution_task_id"):
            self.assertEqual(getattr(deploy_after, field), getattr(deploy_before, field))

    def test_selecting_active_deploy_does_not_queue_duplicate_rollout(self):
        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            response = self.select(deploy=self.active_deploy)

        self.assertEqual(response.status_code, 200, response.content)
        app_task.assert_not_called()
        db_task.assert_not_called()
        self.service.refresh_from_db()
        self.assertEqual(self.service.active_revision_id, self.active_revision.pk)
        self.assertEqual(self.service.selected_deploy_id, self.active_deploy.pk)

    def test_failed_candidate_unselection_does_not_clear_active_projection(self):
        self.candidate.status = DeploymentStatusChoices.FAILED
        self.candidate.save(update_fields=["status"])
        selected = self.select()
        self.assertEqual(selected.status_code, 200, selected.content)

        with patch("core.app_cache.invalidate_all_services") as invalidate_cache:
            response = self.client.post(
                "/deploy/unset_deploy/",
                {
                    "service_id": str(self.service.pk),
                    "deploy_id": str(self.candidate.pk),
                },
                format="json",
            )

        invalidate_cache.assert_called_once()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["selection_persisted"])
        self.assertIsNone(response.json()["candidate_deploy"])
        self.service.refresh_from_db()
        self.assertEqual(self.service.active_revision_id, self.active_revision.pk)
        self.assertEqual(self.service.selected_deploy_id, self.active_deploy.pk)
        self.assertIsNone(self.service.candidate_deploy_id)
        self.assertEqual(self.service.lifecycle_generation, 7)

    def test_release_rollback_rejects_empty_prepaid_balance_without_lifecycle_mutation(self):
        self.owner.balance = Decimal("0.000")
        self.owner.save(update_fields=["balance"])

        response = self.client.post(
            f"/deploy/{self.active_deploy.pk}/rollback/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 402, response.content)
        self.assertEqual(response.json()["code"], "INSUFFICIENT_BALANCE")
        self.service.refresh_from_db()
        self.active_deploy.refresh_from_db()
        self.assertEqual(self.service.status, SERVICE_STATUS_CHOICES.RUNNING)
        self.assertEqual(self.service.desired_state, "running")
        self.assertEqual(self.service.lifecycle_generation, 7)
        self.assertEqual(self.service.task_id, "active-runtime-task")
        self.assertEqual(self.active_deploy.status, DeploymentStatusChoices.SUCCEEDED)

    def test_explicit_start_rejects_empty_prepaid_balance_without_mutating_lifecycle(self):
        self.owner.balance = Decimal("0.000")
        self.owner.save(update_fields=["balance"])

        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            response = self.start()

        self.assertEqual(response.status_code, 402, response.content)
        self.assertEqual(response.json()["code"], "INSUFFICIENT_BALANCE")
        app_task.assert_not_called()
        db_task.assert_not_called()

        self.service.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.service.status, SERVICE_STATUS_CHOICES.RUNNING)
        self.assertEqual(self.service.desired_state, "running")
        self.assertEqual(self.service.lifecycle_generation, 7)
        self.assertEqual(self.candidate.status, DeploymentStatusChoices.SUCCEEDED)

    def test_rebuild_rejects_empty_prepaid_balance_before_teardown(self):
        self.owner.balance = Decimal("0.000")
        self.owner.save(update_fields=["balance"])

        with (
            patch("deploy.apis.DBDeployer.remove") as remove_database,
            patch("deploy.apis.SwarmRuntime.remove_service_group") as remove_swarm,
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            response = self.client.post(
                f"/deploy/{self.candidate.pk}/rebuild/",
                {},
                format="json",
            )

        self.assertEqual(response.status_code, 402, response.content)
        self.assertEqual(response.json()["code"], "INSUFFICIENT_BALANCE")
        remove_database.assert_not_called()
        remove_swarm.assert_not_called()
        app_task.assert_not_called()
        db_task.assert_not_called()

        self.service.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.service.status, SERVICE_STATUS_CHOICES.RUNNING)
        self.assertEqual(self.service.desired_state, "running")
        self.assertEqual(self.service.lifecycle_generation, 7)
        self.assertEqual(self.service.task_id, "active-runtime-task")
        self.assertEqual(self.candidate.status, DeploymentStatusChoices.SUCCEEDED)

    def test_explicit_start_queues_application_task_and_initializes_fences(self):
        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.start()

        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(app_task.call_count, 1)
        self.assertEqual(app_task.call_args.kwargs["args"], [str(self.candidate.pk)])
        self.assertEqual(app_task.call_args.kwargs["task_id"], response.json()["task_id"])
        db_task.assert_not_called()

        self.service.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.service.status, SERVICE_STATUS_CHOICES.QUEUED)
        self.assertEqual(self.service.desired_state, "running")
        self.assertEqual(self.service.lifecycle_generation, 8)
        self.assertEqual(self.service.task_id, response.json()["task_id"])
        self.assertEqual(self.candidate.status, DeploymentStatusChoices.PENDING)
        self.assertEqual(self.candidate.execution_task_id, response.json()["task_id"])
        self.assertEqual(self.candidate.expected_lifecycle_generation, 8)
        self.assertEqual(self.candidate.expected_active_revision_id, str(self.active_revision.pk))
        # Queueing a candidate does not activate it before runtime readiness.
        self.assertEqual(self.service.active_revision_id, self.active_revision.pk)

    def test_explicit_start_routes_database_deployments_to_database_task(self):
        db_deploy = Deploy.objects.create(
            name="mysql-release",
            service=self.service,
            created_by=self.owner,
            config={"platform": "mysql", "root_password": "test-password"},
        )

        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.start(db_deploy)

        self.assertEqual(response.status_code, 202, response.content)
        app_task.assert_not_called()
        db_task.assert_called_once()
        self.assertEqual(db_task.call_args.kwargs["args"], [str(db_deploy.pk)])
        self.assertEqual(db_task.call_args.kwargs["task_id"], response.json()["task_id"])

    def test_selection_permission_does_not_grant_explicit_start(self):
        ServiceShare.objects.create(
            service=self.service,
            target_user=self.other,
            shared_by=self.owner,
            rules={"can_view": True, "can_deploy_select": True, "can_start": False},
        )
        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            selection = self.select(user=self.other)
            start = self.start()

        self.assertEqual(selection.status_code, 200, selection.content)
        self.assertEqual(start.status_code, 403, start.content)
        app_task.assert_not_called()
        db_task.assert_not_called()
        self.service.refresh_from_db()
        self.assertEqual(self.service.lifecycle_generation, 7)
        self.assertEqual(self.service.active_revision_id, self.active_revision.pk)

    def test_cross_service_candidate_is_rejected_without_queueing(self):
        other_service = Service.objects.create(
            name="selection-other-service",
            user=self.owner,
            plan=self.plan,
            network=self.network,
        )
        foreign_deploy = Deploy.objects.create(
            name="foreign-release",
            service=other_service,
            created_by=self.owner,
            config={"platform": "docker"},
        )
        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            response = self.select(deploy=foreign_deploy)

        self.assertEqual(response.status_code, 400)
        app_task.assert_not_called()
        db_task.assert_not_called()
        self.service.refresh_from_db()
        self.assertEqual(self.service.lifecycle_generation, 7)

    def test_explicit_start_still_rejects_a_busy_service(self):
        Service.objects.filter(pk=self.service.pk).update(
            status=SERVICE_STATUS_CHOICES.QUEUED,
        )
        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            response = self.start()

        self.assertEqual(response.status_code, 409, response.content)
        app_task.assert_not_called()
        db_task.assert_not_called()
        self.service.refresh_from_db()
        self.assertEqual(self.service.lifecycle_generation, 7)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, DeploymentStatusChoices.SUCCEEDED)

    def test_selecting_stopped_service_persists_candidate_without_starting_runtime(self):
        from core.global_settings.config import SERVICE_STATUS_CHOICES

        Service.objects.filter(pk=self.service.pk).update(
            status=SERVICE_STATUS_CHOICES.STOPPED,
            desired_state="stopped",
        )
        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
            patch("deploy.apis._queue_deploy_start") as queue_start,
        ):
            response = self.select()

        self.assertEqual(response.status_code, 200, response.content)
        app_task.assert_not_called()
        db_task.assert_not_called()
        queue_start.assert_not_called()
        self.service.refresh_from_db()
        self.assertEqual(self.service.status, SERVICE_STATUS_CHOICES.STOPPED)
        self.assertEqual(self.service.desired_state, "stopped")
        self.assertEqual(self.service.candidate_deploy_id, self.candidate.pk)
        self.assertEqual(self.service.active_revision_id, self.active_revision.pk)

    def test_deploy_list_refresh_budget_is_separate_from_mutation_budget(self):
        from django.core.cache import cache

        cache.clear()
        for _ in range(25):
            response = self.client.get(
                f"/deploy/?service_id={self.service.pk}&page=1"
            )
            self.assertEqual(response.status_code, 200, response.content)

    def test_ready_app_child_selection_does_not_dispatch_child_deployment(self):
        from app_catalog.models import ApplicationInstance, ApplicationStatus

        instance = ApplicationInstance.objects.create(
            name="selection-ready-app",
            catalog_id="selection-ready-app",
            created_by=self.owner,
            status=ApplicationStatus.RUNNING,
        )
        ApplicationInstanceService.objects.create(
            instance=instance,
            service=self.service,
            deploy=self.active_deploy,
            service_key="web",
        )

        with (
            patch("deploy.apis.deploy_task.apply_async") as app_task,
            patch("deploy.apis.run_db_deploy.apply_async") as db_task,
        ):
            response = self.select()

        self.assertEqual(response.status_code, 200, response.content)
        app_task.assert_not_called()
        db_task.assert_not_called()
        self.service.refresh_from_db()
        self.assertEqual(self.service.active_revision_id, self.active_revision.pk)
        self.assertEqual(self.service.lifecycle_generation, 7)
