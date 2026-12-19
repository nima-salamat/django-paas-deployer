from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


class IntegratedLifecycleContractTests(unittest.TestCase):
    def read(self, path):
        return (ROOT / path).read_text(encoding="utf-8")

    def test_catalog_install_snapshots_definition_and_private_network(self):
        models = self.read("app_catalog/models.py")
        services = self.read("app_catalog/services.py")
        self.assertIn("definition_snapshot = models.JSONField", models)
        self.assertIn("network = models.OneToOneField", models)
        self.assertIn("definition_snapshot={", services)
        self.assertIn("copy.deepcopy(definition.data)", services)
        self.assertIn('"_application_orchestration"', services)
        self.assertIn("network=network", services)

    def test_duplicate_application_start_does_not_reassign_owner(self):
        executor = self.read("app_catalog/executor.py")
        self.assertIn('if instance.status == ApplicationStatus.DEPLOYING:', executor)
        self.assertIn('current_owner and requested_owner and current_owner != requested_owner', executor)

    def test_catalog_labels_reach_container(self):
        deploy_service = self.read("deployments/celery/services/deploy_service.py")
        self.assertIn('**dict(cfg.get("labels") or {})', deploy_service)
        container = self.read("deployments/core/orchestrator.py")
        self.assertIn('"application.id"', self.read("app_catalog/services.py"))
        self.assertIn('"managed-by": "django-paas-deployer"', container)

    def test_global_docker_prune_is_not_performed_by_deployment_cleanup(self):
        cleanup = self.read("deployments/core/cleanup.py")
        self.assertIn("host-wide Docker GC is operator-managed", cleanup)
        self.assertNotIn("Image.prune_dangling_images()", cleanup)

    def test_stale_name_conflict_cleanup_checks_ownership(self):
        container = self.read("deployments/core/manager/container_manager.py")
        self.assertIn("ownership mismatch", container)
        self.assertIn('labels.get("managed-by")', container)

    def test_manual_selection_is_separate_from_explicit_fenced_start(self):
        api = self.read("deploy/apis.py")
        selection = api.split("def set_deploy_apiview", 1)[1].split(
            'def unset_deploy_apiview', 1
        )[0]
        queue_start = api.split("def _queue_deploy_start", 1)[1].split(
            "class DeployViewSet", 1
        )[0]
        explicit_start = api.split("def start(self, request, pk=None):", 1)[1].split(
            "def cancel(", 1
        )[0]
        self.assertNotIn("_queue_deploy_start(", selection)
        self.assertIn('"candidate_deploy": str(deploy_item.id)', selection)
        self.assertIn('"selection_persisted": True', selection)
        self.assertIn("candidate_deploy_id=deploy_item.pk", selection)
        self.assertIn("StateManager.transition_service", queue_start)
        self.assertIn("deploy_task.apply_async", queue_start)
        self.assertIn("run_db_deploy.apply_async", queue_start)
        self.assertIn("return _queue_deploy_start(request, deploy)", explicit_start)
        self.assertNotIn("activate_revision_locked(", selection)
        self.assertNotIn("active_revision_id=None", selection)

    def test_catalog_duplicate_ids_are_rejected(self):
        catalog = self.read("app_catalog/catalog.py")
        self.assertIn("Duplicate catalog id", catalog)


    def test_optional_service_cancel_does_not_fail_application(self):
        executor = self.read("app_catalog/executor.py")
        self.assertIn("required.get(b.service_key, True)", executor)
        self.assertIn("DeploymentStatusChoices.CANCELLED", executor)

    def test_application_delete_requires_terminal_state(self):
        api = self.read("app_catalog/apis.py")
        self.assertIn('instance.stage = "deletion_pending"', api)
        self.assertIn("_queue_ready_app_deletion(", api)
        self.assertIn("cleanup_terminal_application", api)

    def test_selected_activation_still_occurs_after_readiness(self):
        orchestrator = self.read("deployments/core/orchestrator.py")
        # In the Swarm-only lifecycle, readiness is owned by the runtime
        # adapter and is a barrier before resource journaling and activation.
        ready_marker = "runtime.wait_ready("
        activation = "if self._activation_callback is not None:"
        self.assertLess(orchestrator.index(ready_marker), orchestrator.index(activation))


if __name__ == "__main__":
    unittest.main()


def test_catalog_gate_uses_installed_plan_snapshot_not_live_catalog():
    text = (ROOT / "app_catalog/tasks.py").read_text()
    assert "ApplicationStackExecutor(instance_id)._load()" in text
    assert "ApplicationCatalog.get(instance.catalog_id)" not in text

def test_internal_catalog_services_do_not_join_public_proxy_network_without_port():
    text = (ROOT / "deployments/core/deploy.py").read_text()
    assert "bool(self.port)" in text
    assert 'NetworkSpec(name="proxy_net"' in text



def test_application_reconciliation_recovers_lost_start_and_cancel_tasks():
    text = (ROOT / "app_catalog/tasks.py").read_text()
    assert "status=ApplicationStatus.PENDING" in text
    assert "start_application_installation.delay" in text
    assert "cancel_application_installation" in text
    assert "pending_deletions = ApplicationInstance.objects.filter(" in text
    assert "cleanup_terminal_application()" in text

def test_application_queue_failure_does_not_leave_permanent_pending_state():
    text = (ROOT / "app_catalog/apis.py").read_text()
    assert "APPLICATION_TASK_QUEUE_FAILED" in text
    assert "HTTP_503_SERVICE_UNAVAILABLE" in text
