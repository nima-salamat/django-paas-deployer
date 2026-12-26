from pathlib import Path
import threading

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_base_image_build_is_dedicated_task_and_routed():
    tasks = (ROOT / "deployments/celery/tasks.py").read_text(encoding="utf-8")
    settings = (ROOT / "config/settings.py").read_text(encoding="utf-8")
    assert "build_registered_base_image(" in tasks
    assert "task_id=str(self.request.id)" in tasks
    assert "force_rebuild=bool(force_rebuild)" in tasks
    assert '"deployments.celery.tasks.build_base_runtime_image": {"queue": "base-images"}' in settings


def test_force_cancel_releases_base_leases_and_preserves_running_service():
    runtime = (ROOT / "services/api/runtime.py").read_text(encoding="utf-8")
    assert "release_base_image_leases(" in runtime
    assert "SERVICE_STATUS_CHOICES.RUNNING if running else SERVICE_STATUS_CHOICES.STOPPED" in runtime


def test_base_runtime_image_has_build_task_ownership_fields():
    models = (ROOT / "deploy/models/base_images.py").read_text(encoding="utf-8")
    migration_task = (ROOT / "deploy/migrations/0012_base_runtime_build_task.py").read_text(encoding="utf-8")
    migration_owner = (ROOT / "deploy/migrations/0013_base_runtime_build_owner.py").read_text(encoding="utf-8")
    assert "build_task_id = models.CharField" in models
    assert "build_owner_deployment_id = models.CharField" in models
    assert 'name="build_task_id"' in migration_task
    assert 'name="build_owner_deployment_id"' in migration_owner


def test_force_cancel_does_not_hardcode_service_stopped_state():
    runtime = (ROOT / "services/api/runtime.py").read_text(encoding="utf-8")
    assert "fallback_status = SERVICE_STATUS_CHOICES.RUNNING if running else SERVICE_STATUS_CHOICES.STOPPED" in runtime


def test_wait_for_base_build_uses_ready_db_state_before_docker_tag():
    source = (ROOT / "deploy/base_images.py").read_text(encoding="utf-8")
    assert 'status == BaseRuntimeImage.Status.READY' in source
    assert 'return _docker_image_exists(image_ref)' in source
    # A Docker tag appearing while BUILDING must not itself release waiters.
    assert 'if _docker_image_exists(image_ref):\n            return True' not in source


def test_base_image_queue_has_dedicated_worker_and_no_deployment_worker_consumption():
    compose = (ROOT.parent / "compose.yaml").read_text(encoding="utf-8")
    assert "base-image-worker:" in compose
    assert "- base-images" in compose
    deployment_block = compose.split("deployment-worker:", 1)[1].split("base-image-worker:", 1)[0]
    generic_block = compose.split("celery:", 1)[1].split("deployment-worker:", 1)[0]
    assert "base-images" not in deployment_block
    assert "base-images" not in generic_block


def test_shared_base_image_wait_is_cancelled_without_waiting_for_timeout():
    from deploy.base_images import _wait_for_existing_build
    from deployments.common.exceptions import DeploymentCancelled

    with pytest.raises(DeploymentCancelled) as exc_info:
        _wait_for_existing_build(
            "missing-row",
            "paas-base/python-slim:3.11-r1",
            timeout=600,
            cancel_check=lambda: True,
        )

    assert exc_info.value.stage == "cancelled"


def test_base_image_stream_watches_owner_without_cancel_callback():
    from deployments.common.exceptions import StaleDeploymentWorkerError
    from deployments.core.manager.image_manager import Image

    class BlockingResponse:
        def __init__(self):
            self.closed = threading.Event()

        def close(self):
            self.closed.set()

    response = BlockingResponse()
    manager = Image.__new__(Image)

    def blocked_stream(_response):
        assert response.closed.wait(2), "ownership watcher did not close the blocked stream"
        yield {"stream": "build resumed"}

    manager._iter_build_stream = blocked_stream

    def lost_ownership():
        raise StaleDeploymentWorkerError("base-image task ownership was revoked")

    with pytest.raises(StaleDeploymentWorkerError):
        manager._handle_build_stream_collect_id(
            response,
            cancel_check=None,
            ownership_check=lost_ownership,
            timeout_seconds=2,
        )

    assert response.closed.is_set()


def test_base_image_wait_detects_terminal_celery_task_state():
    source = (ROOT / "deploy" / "base_images.py").read_text(encoding="utf-8")
    wait_block = source.split("def _wait_for_existing_build", 1)[1].split("def ", 1)[0]

    assert 'current_app.AsyncResult(task_id).state' in wait_block
    assert '{"FAILURE", "REVOKED", "SUCCESS"}' in wait_block
    assert 'status=BaseRuntimeImage.Status.FAILED' in wait_block
    assert 'build_task_id=task_id' in wait_block


def test_base_image_monitor_revokes_task_after_fencing_it():
    source = (ROOT / "deployments" / "celery" / "monitoring" / "reconciliation.py").read_text(encoding="utf-8")
    reconcile = source.split("def _reconcile_base_runtime_builds", 1)[1]
    assert 'current_app.control.revoke(previous_task_id, terminate=False)' in reconcile



def test_deployment_base_image_dispatch_pins_task_to_dedicated_queue_and_logs_publish():
    source = (ROOT / "deploy" / "base_images.py").read_text(encoding="utf-8")
    assert 'queue=BASE_IMAGE_TASK_QUEUE' in source
    assert 'routing_key=BASE_IMAGE_TASK_QUEUE' in source
    assert 'Published deployment-required base-image task' in source
    assert 'Timed out waiting for dispatched base-image task' in source


def test_base_image_worker_logs_task_receipt_and_execution_boundary():
    source = (ROOT / "deployments" / "celery" / "task_handlers" / "base_images.py").read_text(encoding="utf-8")
    block = source.split("def handle_build_base_runtime_image", 1)[1]
    assert "Base-image worker accepted task" in block
    assert "Base-image worker starting registered build" in block
    assert "Base-image worker completed task" in block
