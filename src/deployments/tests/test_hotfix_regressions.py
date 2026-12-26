from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]


class DeploymentHotfixRegressionTests(unittest.TestCase):
    """Source-level guards for production hotfixes that need runtime integration coverage."""

    @classmethod
    def setUpClass(cls):
        cls.manager = (ROOT / "deployments/core/state/manager.py").read_text(encoding="utf-8")
        cls.swarm = (ROOT / "deployments/core/swarm.py").read_text(encoding="utf-8")
        cls.schedules = (ROOT / "deployments/celery/schedules.py").read_text(encoding="utf-8")
        cls.reconciliation = (ROOT / "deployments/celery/monitoring/reconciliation.py").read_text(encoding="utf-8")

    def test_terminal_cancellation_transition_imports_service_model(self):
        method = self.manager.split("def transition_deploy_system_terminal", 1)[1].split(
            "def finalize_pending_cancellation", 1
        )[0]
        self.assertIn("from services.models import Service", method)
        self.assertIn("Service.objects.select_for_update()", method)

    def test_external_database_service_creation_preserves_deterministic_name(self):
        method = self.swarm.split("def apply_external_image_service", 1)[1].split(
            "def _managed_service_labels", 1
        )[0]
        self.assertIn("self.client.services.create(image_ref, **kwargs)", method)
        self.assertNotIn('if key != "name"', method)

    def test_desired_state_database_restart_uses_database_worker(self):
        helper = self.reconciliation.split("def _queue_desired_state_deployment", 1)[1].split(
            "def _reconcile_desired_state", 1
        )[0]
        self.assertIn("run_db_deploy if platform in DB_PLATFORMS else app_deploy", helper)
        desired = self.reconciliation.split("def _reconcile_desired_state", 1)[1].split(
            "def _reconcile_service_runtime", 1
        )[0]
        self.assertGreaterEqual(
            desired.count("_queue_desired_state_deployment(service, revision_deploy)"),
            2,
        )

    def test_database_services_are_excluded_from_generic_swarm_reconciliation(self):
        helper = self.reconciliation.split("def _is_database_service", 1)[1].split(
            "def _queue_desired_state_deployment", 1
        )[0]
        self.assertIn("DB_PLATFORMS", helper)
        reconcile = self.reconciliation.split("def _reconcile_service_runtime_swarm", 1)[1].split(
            "def _reconcile_base_runtime_builds", 1
        )[0]
        self.assertIn("_is_database_service(service, db_deploy)", reconcile)

    def test_planless_create_is_skipped_before_execution(self):
        reconcile = self.reconciliation.split("def _reconcile_service_runtime_swarm", 1)[1].split(
            "def _reconcile_base_runtime_builds", 1
        )[0]
        self.assertIn("decision.action in {", reconcile)
        self.assertIn("and plan is None", reconcile)
        self.assertIn("no native DeploymentPlan is available", reconcile)


if __name__ == "__main__":
    unittest.main()
