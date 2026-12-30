from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from app_catalog import tasks


class ApplicationTaskDispatchTests(TestCase):
    def test_schedule_next_dispatches_child_deploy_directly(self):
        dispatch = SimpleNamespace(
            binding_id=11,
            deploy_id=22,
            instance_id="instance-1",
            service_key="mariadb",
            task_id="child-task-1",
            platform="docker",
        )

        with patch("app_catalog.tasks.ApplicationStackExecutor") as executor_cls,              patch("app_catalog.tasks.deploy_task.apply_async") as apply_async:
            executor_cls.return_value.reconcile.return_value = [dispatch]

            tasks._schedule_next("instance-1")

        apply_async.assert_called_once()
        kwargs = apply_async.call_args.kwargs
        assert apply_async.call_args.args == ()
        assert kwargs["args"] == ["22"]
        assert kwargs["task_id"] == "child-task-1"
        assert kwargs["queue"] == "deployments"
        assert kwargs["link"].args == ("instance-1", "mariadb", "child-task-1")
        assert kwargs["link_error"].args == ("instance-1", "mariadb", "child-task-1")

    def test_schedule_next_dispatches_database_children_to_db_worker(self):
        dispatch = SimpleNamespace(
            binding_id=11,
            deploy_id=22,
            instance_id="instance-1",
            service_key="mariadb",
            task_id="child-db-task-1",
            platform="mariadb",
        )

        plan = SimpleNamespace(platform="mariadb")
        service = SimpleNamespace(plan=plan)
        binding = SimpleNamespace(service=service)

        with patch("app_catalog.tasks.ApplicationStackExecutor") as executor_cls,              patch("app_catalog.tasks.ApplicationInstanceService.objects.select_related") as select_related,              patch("app_catalog.tasks.run_db_deploy.apply_async") as apply_db,              patch("app_catalog.tasks.deploy_task.apply_async") as apply_app:
            select_related.return_value.filter.return_value.first.return_value = binding
            executor_cls.return_value.reconcile.return_value = [dispatch]

            tasks._schedule_next("instance-1")

        apply_db.assert_called_once()
        apply_app.assert_not_called()
        kwargs = apply_db.call_args.kwargs
        assert kwargs["args"] == ["22"]
        assert kwargs["task_id"] == "child-db-task-1"
        assert kwargs["queue"] == "deployments"
        assert kwargs["link"].args == ("instance-1", "mariadb", "child-db-task-1")
        assert kwargs["link_error"].args == ("instance-1", "mariadb", "child-db-task-1")

    def test_schedule_next_clears_claim_when_child_publish_fails(self):
        dispatch = SimpleNamespace(
            binding_id=11,
            deploy_id=22,
            instance_id="instance-1",
            service_key="mariadb",
            task_id="child-task-1",
        )

        with patch("app_catalog.tasks.ApplicationStackExecutor") as executor_cls,              patch(
                 "app_catalog.tasks.deploy_task.apply_async",
                 side_effect=RuntimeError("broker unavailable"),
             ),              patch("app_catalog.tasks.ApplicationInstanceService.objects.filter") as filter_mock:
            filter_mock.return_value.update.return_value = 1
            executor_cls.return_value.reconcile.return_value = [dispatch]

            tasks._schedule_next("instance-1")

        filter_mock.assert_called_once_with(
            pk=11,
            dispatched_at__isnull=False,
        )
        filter_mock.return_value.update.assert_called_once_with(
            dispatched_at=None,
            dispatch_task_id="",
        )


    def test_failure_cleanup_dispatches_stop_for_deploying_child(self):
        dispatch_plan = SimpleNamespace(topological_order=lambda: ("database", "web"))
        owner = SimpleNamespace(
            pk="instance-1",
            status=tasks.ApplicationStatus.STOPPING,
            stage="failure_cleanup",
            runtime_operation="failure",
            runtime_operation_generation=9,
        )
        service = SimpleNamespace(
            pk=7,
            status="deploying",
            desired_state="stopped",
            lifecycle_generation=4,
            deploy_started=None,
            task_id="deploy-web",
        )
        binding = SimpleNamespace(
            service=service,
            service_id=7,
            service_key="web",
        )

        with (
            patch("app_catalog.tasks.ApplicationStackExecutor") as executor_cls,
            patch("app_catalog.tasks.ApplicationInstance.objects.select_for_update") as app_lock,
            patch("app_catalog.tasks.ApplicationInstanceService.objects.select_for_update") as binding_lock,
            patch("app_catalog.tasks.Service.objects.select_for_update") as service_lock,
            patch("app_catalog.tasks.bump_lifecycle", return_value=5),
            patch("deployments.core.state.manager.StateManager.transition_service") as transition,
            patch("app_catalog.tasks.stop_service_task.apply_async") as stop_async,
        ):
            executor_cls.return_value._load.return_value = (None, dispatch_plan)
            app_lock.return_value.filter.return_value.first.return_value = owner
            binding_lock.return_value.filter.return_value.first.return_value = binding
            service_lock.return_value.filter.return_value.first.return_value = service

            result = tasks._continue_application_stop(
                "instance-1",
                9,
                failure_cleanup=True,
            )

        assert result["dispatched"] == "web"
        assert stop_async.call_args.kwargs["args"] == ["7"]
        assert stop_async.call_args.kwargs["queue"] == "deployments"
        assert stop_async.call_args.kwargs["link"].args == ("instance-1", "web", 9)
        transition.assert_called_once()


    def test_failure_cleanup_dispatches_stop_for_already_running_sibling(self):
        dispatch_plan = SimpleNamespace(topological_order=lambda: ("database", "web"))
        owner = SimpleNamespace(
            pk="instance-2",
            status=tasks.ApplicationStatus.STOPPING,
            stage="failure_cleanup",
            runtime_operation="failure",
            runtime_operation_generation=12,
        )
        service = SimpleNamespace(
            pk=8,
            status="running",
            desired_state="stopped",
            lifecycle_generation=6,
            deploy_started=None,
            task_id="",
            save=lambda **kwargs: None,
        )
        binding = SimpleNamespace(
            service=service,
            service_id=8,
            service_key="web",
        )

        with (
            patch("app_catalog.tasks.ApplicationStackExecutor") as executor_cls,
            patch("app_catalog.tasks.ApplicationInstance.objects.select_for_update") as app_lock,
            patch("app_catalog.tasks.ApplicationInstanceService.objects.select_for_update") as binding_lock,
            patch("app_catalog.tasks.Service.objects.select_for_update") as service_lock,
            patch("app_catalog.tasks.stop_service_task.apply_async") as stop_async,
        ):
            executor_cls.return_value._load.return_value = (None, dispatch_plan)
            app_lock.return_value.filter.return_value.first.return_value = owner
            binding_lock.return_value.filter.return_value.first.return_value = binding
            service_lock.return_value.filter.return_value.first.return_value = service

            result = tasks._continue_application_stop(
                "instance-2",
                12,
                failure_cleanup=True,
            )

        assert result["dispatched"] == "web"
        assert stop_async.call_args.kwargs["args"] == ["8"]
        assert stop_async.call_args.kwargs["queue"] == "deployments"
        assert stop_async.call_args.kwargs["link"].args == ("instance-2", "web", 12)
