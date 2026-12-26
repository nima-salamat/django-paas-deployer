"""Regression tests for deployment scheduler wiring."""

from pathlib import Path
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[3]


def test_swarm_sync_uses_django_timezone_api():
    source = (ROOT / "src" / "deployments" / "core" / "swarm.py").read_text(encoding="utf-8")

    assert "from django.utils import timezone" in source
    assert "now = timezone.now()" in source
    assert '__import__("django.utils.timezone", fromlist=["timezone"]).timezone.now()' not in source


def test_monitor_does_not_reconcile_without_distributed_scheduler_gate():
    source = (ROOT / "src" / "deployments" / "celery" / "schedules.py").read_text(encoding="utf-8")

    gate = source.split("def _distributed_scheduler_gate", 1)[1].split(
        "@shared_task(bind=True, name=\"deployments.celery.schedules.monitor_services\")", 1
    )[0]
    assert 'status": "scheduler_unavailable"' in gate
    assert "skipping mutation tick" in gate
    assert "threading.Thread" in gate
    assert "redis.call('expire'" in gate
    assert "finally:" in gate


def test_monitor_scheduler_lease_renews_during_long_reconciliation(monkeypatch):
    import sys
    import time
    from types import SimpleNamespace

    from deployments.celery import schedules

    class FakeRedis:
        def __init__(self):
            self.values = {}
            self.deadlines = {}
            self.renewals = 0
            self.deleted = False

        def set(self, key, value, nx=False, ex=None):
            self.get(key)
            if nx and key in self.values:
                return False
            self.values[key] = value
            if ex is not None:
                self.deadlines[key] = time.monotonic() + ex
            return True

        def get(self, key):
            if self.deadlines.get(key, float("inf")) <= time.monotonic():
                self.values.pop(key, None)
                self.deadlines.pop(key, None)
            return self.values.get(key)

        def eval(self, script, _numkeys, key, token, *args):
            self.get(key)
            if "redis.call('set'" in script:
                if self.values.get(key) != args[0]:
                    return 0
                self.values[token] = args[1]
                self.deadlines[token] = time.monotonic() + int(args[2])
                return 1
            if self.values.get(key) != token:
                return 0
            if "expire" in script:
                self.renewals += 1
                self.deadlines[key] = time.monotonic() + int(args[0])
                return 1
            self.deleted = True
            del self.values[key]
            self.deadlines.pop(key, None)
            return 1

    client = FakeRedis()
    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(
        Redis=SimpleNamespace(from_url=lambda *_args, **_kwargs: client)
    ))
    monkeypatch.setattr(schedules, "runtime_policies", lambda: {
        "monitor_enabled": True,
        "scheduler_lock_seconds": 5,
        "monitor_interval_seconds": 1,
    })

    def long_tick(_self):
        time.sleep(5.3)
        assert client.get("deployer:monitor:lock") is not None
        return {"status": "ok"}

    task = schedules._distributed_scheduler_gate(long_tick)
    result = task(SimpleNamespace(request=SimpleNamespace(id="test-task")))

    assert result["status"] == "ok"
    assert client.renewals >= 1
    assert client.deleted
    assert "deployer:monitor:lock" not in client.values
    assert client.get("deployer:monitor:last_run") is not None


def test_monitor_stops_after_lease_loss_and_old_owner_cannot_release_or_write_cadence(monkeypatch):
    import sys
    import threading
    import time
    from types import SimpleNamespace

    from deployments.celery import schedules

    renewal_failed = threading.Event()

    class FakeRedis:
        def __init__(self):
            self.values = {}
            self.fail_renewal = True

        def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return False
            self.values[key] = value
            return True

        def get(self, key):
            return self.values.get(key)

        def eval(self, script, numkeys, key, token, *args):
            if "expire" in script:
                # Model expiry followed by a second monitor acquiring the key.
                self.values[key] = "second-monitor-owner"
                renewal_failed.set()
                return 0
            if "redis.call('set'" in script:
                if self.values.get(key) != token:
                    return 0
                self.values[args[0]] = args[1]
                return 1
            if self.values.get(key) == token:
                del self.values[key]
                return 1
            return 0

    client = FakeRedis()
    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(
        Redis=SimpleNamespace(from_url=lambda *_args, **_kwargs: client)
    ))
    monkeypatch.setattr(schedules, "runtime_policies", lambda: {
        "monitor_enabled": True,
        "scheduler_lock_seconds": 5,
        "monitor_interval_seconds": 1,
    })
    continue_scan = threading.Event()
    mutations = []

    def blocked_scan(_self):
        continue_scan.wait(timeout=4)
        if not schedules._monitor_lease_lost():
            mutations.append("unsafe-next-operation")
        return {"status": "ok"}

    task = schedules._distributed_scheduler_gate(blocked_scan)
    result_holder = []
    runner = threading.Thread(
        target=lambda: result_holder.append(
            task(SimpleNamespace(request=SimpleNamespace(id="first-monitor")))
        )
    )
    runner.start()
    assert renewal_failed.wait(timeout=3)
    continue_scan.set()
    runner.join(timeout=3)

    assert not runner.is_alive()
    assert mutations == []
    assert result_holder == [{"status": "lease_lost"}]
    assert client.get("deployer:monitor:lock") == "second-monitor-owner"
    assert client.get("deployer:monitor:last_run") is None


def test_monitor_redis_renewal_exception_fails_closed(monkeypatch):
    import sys
    import threading
    import time
    from types import SimpleNamespace

    from deployments.celery import schedules

    class FakeRedis:
        def __init__(self):
            self.values = {}
            self.renewal_raised = threading.Event()

        def set(self, key, value, nx=False, ex=None):
            self.values[key] = value
            return True

        def get(self, key):
            return self.values.get(key)

        def eval(self, script, _numkeys, key, token, *args):
            if "expire" in script:
                self.renewal_raised.set()
                raise ConnectionError("redis unavailable")
            if "redis.call('set'" in script and self.values.get(key) == token:
                return 1
            return 0

    client = FakeRedis()
    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(
        Redis=SimpleNamespace(from_url=lambda *_args, **_kwargs: client)
    ))
    monkeypatch.setattr(schedules, "runtime_policies", lambda: {
        "monitor_enabled": True,
        "scheduler_lock_seconds": 5,
        "monitor_interval_seconds": 1,
    })
    continue_scan = threading.Event()
    entered_scan = threading.Event()

    def blocked_scan(_self):
        entered_scan.set()
        continue_scan.wait(timeout=4)
        assert schedules._monitor_lease_lost()
        return {"status": "ok"}

    task = schedules._distributed_scheduler_gate(blocked_scan)
    result_holder = []
    runner = threading.Thread(
        target=lambda: result_holder.append(
            task(SimpleNamespace(request=SimpleNamespace(id="redis-error-monitor")))
        )
    )
    runner.start()
    assert entered_scan.wait(timeout=2)
    # Renewal interval is lock_seconds // 3; wait on the shared loss signal via
    # the Redis fake, without allowing the monitor scan to continue yet.
    assert client.renewal_raised.wait(timeout=3)
    continue_scan.set()
    runner.join(timeout=3)
    assert not runner.is_alive()
    assert result_holder == [{"status": "lease_lost"}]


def test_monitor_scan_does_not_start_next_recovery_phase_after_lease_loss(monkeypatch):
    import sys
    import threading
    from types import SimpleNamespace

    from deployments.celery import schedules

    renewal_failed = threading.Event()

    class FakeRedis:
        def __init__(self):
            self.values = {}

        def set(self, key, value, nx=False, ex=None):
            if nx and key in self.values:
                return False
            self.values[key] = value
            return True

        def get(self, key):
            return self.values.get(key)

        def eval(self, script, _numkeys, key, token, *args):
            if "expire" in script:
                self.values[key] = "second-owner"
                renewal_failed.set()
                return 0
            if "redis.call('set'" in script:
                return int(self.values.get(key) == args[0])
            if self.values.get(key) == token:
                self.values.pop(key, None)
                return 1
            return 0

    client = FakeRedis()
    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(
        Redis=SimpleNamespace(from_url=lambda *_args, **_kwargs: client)
    ))
    monkeypatch.setattr(schedules, "runtime_policies", lambda: {
        "monitor_enabled": True,
        "scheduler_lock_seconds": 5,
        "monitor_interval_seconds": 1,
    })
    phase_entered = threading.Event()
    release_phase = threading.Event()
    next_phase = Mock()

    def blocked_first_phase():
        phase_entered.set()
        assert release_phase.wait(timeout=4)

    monkeypatch.setattr(schedules, "_finalize_pending_cancellations", blocked_first_phase)
    monkeypatch.setattr(schedules, "_retry_orphaned_queued_deploys", next_phase)
    task = schedules.monitor_services
    result_holder = []

    def run_monitor():
        task.push_request(id="actual-monitor")
        try:
            result_holder.append(task.run())
        finally:
            task.pop_request()

    runner = threading.Thread(target=run_monitor)
    runner.start()
    assert phase_entered.wait(timeout=2)
    assert renewal_failed.wait(timeout=3)
    release_phase.set()
    runner.join(timeout=3)

    assert not runner.is_alive()
    assert result_holder == [{"status": "lease_lost"}]
    next_phase.assert_not_called()
    assert client.get("deployer:monitor:lock") == "second-owner"


def test_desired_state_reconciliation_skips_while_active_deploy_owns_runtime():
    source = (ROOT / "src" / "deployments" / "celery" / "schedules.py").read_text(encoding="utf-8")

    section = source.split("def _reconcile_desired_state", 1)[1].split(
        "def _reconcile_service_runtime", 1
    )[0]
    assert "active_native_deployment" in section
    assert "if _service_has_active_native_deployment(service):" in section
    assert "swarm_enabled" not in section


def test_service_runtime_reconciliation_fences_against_active_deployments():
    source = (ROOT / "src" / "deployments" / "celery" / "schedules.py").read_text(encoding="utf-8")

    section = source.split("def _reconcile_service_runtime_swarm", 1)[1].split(
        "def _reconcile_service_runtime(", 1
    )[0]
    assert "status__in=ACTIVE_DEPLOY_STATUSES" in section
    assert "cancel_requested=False" in section
    assert "lifecycle_generation=gen" in section


def test_application_catalog_reconcile_schedule_matches_registered_task_name():
    settings = (ROOT / "src" / "config" / "settings.py").read_text(encoding="utf-8")
    tasks = (ROOT / "src" / "app_catalog" / "tasks.py").read_text(encoding="utf-8")

    canonical = "app_catalog.reconcile_application_installations"
    legacy_wrong = "app_catalog.tasks.reconcile_application_installations"

    assert f'"task": "{canonical}"' in settings
    assert canonical in tasks
    assert f'"task": "{legacy_wrong}"' not in settings


def test_ready_app_deletion_can_cancel_rollback_children():
    state = (ROOT / "src" / "deployments" / "common" / "state_machine.py").read_text(encoding="utf-8")
    assert "(DEPLOY_ROLLING_BACK, DEPLOY_CANCELLED)" in state


def test_ready_app_pending_deletion_cannot_be_requeued_for_start():
    tasks = (ROOT / "src" / "app_catalog" / "tasks.py").read_text(encoding="utf-8")
    executor = (ROOT / "src" / "app_catalog" / "executor.py").read_text(encoding="utf-8")
    assert 'stage="deletion_pending"' in tasks
    assert 'instance.cancel_requested or instance.stage == "deletion_pending"' in executor


def test_ready_app_runtime_supervisor_is_scheduled_on_operations_queue():
    settings = (ROOT / "src" / "config" / "settings.py").read_text(encoding="utf-8")
    tasks = (ROOT / "src" / "app_catalog" / "tasks.py").read_text(encoding="utf-8")

    canonical = "app_catalog.supervise_ready_applications"

    assert f'"task": "{canonical}"' in settings
    assert f'"{canonical}": {{"queue": "operations"}}' in settings
    assert f'name="{canonical}"' in tasks


def test_deployment_log_tasks_are_explicitly_registered():
    celery = (ROOT / "src" / "config" / "celery.py").read_text(encoding="utf-8")

    assert "'logs.tasks'" in celery
    assert "'logs'," in celery


def test_service_revision_activation_keeps_legacy_projection_in_sync():
    source = (ROOT / "src" / "services" / "revisioning.py").read_text(encoding="utf-8")

    assert "selected_deploy_id = getattr(revision.source_deploy, \"pk\", None)" in source
    assert "selected_deploy=selected_deploy_id" in source
    assert "selected_deploy_at=timezone.now() if selected_deploy_id else None" in source


def test_start_service_bridges_legacy_selected_deploys():
    source = (ROOT / "src" / "services" / "api" / "runtime.py").read_text(encoding="utf-8")

    assert "ensure_active_revision_for_service" in source
    assert "This service has no deployable revision." in source


def test_successful_deployment_sync_uses_active_revision_as_authority():
    source = (ROOT / "src" / "deployments" / "celery" / "services" / "deploy_service.py").read_text(encoding="utf-8")

    assert "selected_id = None" not in source
    assert 'str(active_revision_id or "") == str(deploy_item.revision_id)' in source


def test_ticket_websocket_reads_user_flags_inside_sync_bridge():
    source = (ROOT / "src" / "tickets" / "consumers.py").read_text(encoding="utf-8")

    assert "is_staff, is_superuser = await self._user_flags(user)" in source
    assert "bool(user.is_staff), bool(user.is_superuser)" in source


def test_locked_revision_queries_do_not_join_nullable_source_deploy():
    revisioning = (ROOT / "src" / "services" / "revisioning.py").read_text(encoding="utf-8")
    authority = (ROOT / "src" / "services" / "lifecycle" / "authority.py").read_text(encoding="utf-8")

    expected = '''    qs = ServiceRevision.objects.all()
    if for_update:
        # Do not select_related() nullable source_deploy while applying
        # PostgreSQL FOR UPDATE; that produces a forbidden outer join.
        qs = qs.select_for_update()
    else:
        qs = qs.select_related("source_deploy")
'''

    assert expected in revisioning
    assert expected in authority


def test_locked_deploy_revision_compilation_does_not_join_nullable_relations():
    source = (ROOT / "src" / "services" / "revisioning.py").read_text(encoding="utf-8")

    locked_section = source.split("def ensure_revision_for_deploy", 1)[1].split("def ", 1)[0]
    assert "Deploy.objects.select_for_update().get(pk=deploy.pk)" in locked_section
    assert '.select_related("service", "created_by")' not in locked_section


def test_rebuild_handles_stopped_service_and_reexecutes_succeeded_deploy():
    apis = (ROOT / "src" / "deploy" / "apis.py").read_text(encoding="utf-8")
    state_machine = (ROOT / "src" / "deployments" / "common" / "state_machine.py").read_text(encoding="utf-8")

    assert 'if service.status != SERVICE_STATUS_CHOICES.STOPPED:' in apis
    assert "(DEPLOY_SUCCEEDED, DEPLOY_PENDING)" in state_machine


def test_revision_artifact_initial_write_bypasses_immutable_model_save():
    source = (ROOT / "src" / "services" / "revisioning.py").read_text(encoding="utf-8")

    assert "ServiceRevision.objects.filter(pk=revision.pk).update(" in source
    assert 'artifact_file=revision.artifact_file.name' in source
    assert 'revision.save(update_fields=["artifact_file", "updated_at"])' not in source


def test_pending_deploys_are_not_timed_out_from_stale_started_at():
    source = (ROOT / "src" / "deployments" / "celery" / "schedules.py").read_text(encoding="utf-8")

    assert 'if locked.status == "running":' in source
    assert "deployment_phase_remaining_seconds" in source
    assert 'status=DeploymentStatusChoices.PENDING,' in source
    assert 'cancel_requested=False,' in source
    assert 'updated_at__lt=cutoff' in source


def test_service_state_facade_forwards_deployment_task_owner():
    source = (ROOT / "src" / "deployments" / "celery" / "service_status.py").read_text(encoding="utf-8")

    assert "task_id: str | None = None" in source
    assert "StateManager.lock_and_get_deployment(" in source
    assert "task_id=task_id" in source


def test_monitor_can_terminalize_a_failed_queued_service():
    source = (ROOT / "src" / "deployments" / "common" / "state_machine.py").read_text(encoding="utf-8")

    assert "(SERVICE_QUEUED, SERVICE_FAILED)" in source


def test_deploy_terminal_sink_is_projection_only_and_preserves_uuid_ids():
    source = (ROOT / "src" / "deployments" / "core" / "sink.py").read_text(encoding="utf-8")

    assert "StateManager.transition_deploy(" not in source
    assert "int(self.deployment_id)" not in source


def test_pending_transition_resets_previous_execution_timestamps():
    source = (ROOT / "src" / "deployments" / "core" / "state" / "manager.py").read_text(encoding="utf-8")

    assert 'if target == sm.DEPLOY_PENDING:' in source
    assert 'updates.setdefault("started_at", None)' in source
    assert 'updates.setdefault("completed_at", None)' in source


def test_pending_cancelled_deployments_have_a_terminal_recovery_path():
    schedules = (ROOT / "src" / "deployments" / "celery" / "schedules.py").read_text(encoding="utf-8")
    state_machine = (ROOT / "src" / "deployments" / "common" / "state_machine.py").read_text(encoding="utf-8")

    recovery = _recovery_source()
    assert "def _finalize_pending_cancellations() -> None:" in recovery
    assert "status=DeploymentStatusChoices.PENDING," in schedules
    assert "cancel_requested=True," in schedules
    assert 'DeploymentStatusChoices.CANCELLED' in schedules
    assert "(SERVICE_QUEUED, SERVICE_STOPPED)" in state_machine


def test_force_cancel_runtime_imports_deployment_state_and_uses_state_manager():
    source = (ROOT / "src" / "services" / "api" / "runtime.py").read_text(encoding="utf-8")

    assert "from deploy.models import Deploy, DeploymentStatusChoices" in source
    assert "StateManager.transition_deploy_system_terminal(" in source
    assert "DeploymentStatusChoices.CANCELLED" in source
    assert 'active_states = {"pending", "queued", "running", "deploying", "stopping"}' not in source


def test_compose_workers_isolate_base_image_queue_from_deployment_workers():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")

    assert "base-image-worker:" in compose
    base_worker = compose.split("base-image-worker:", 1)[1]
    deployment_worker = compose.split("deployment-worker:", 1)[1].split("base-image-worker:", 1)[0]
    assert "-Q" in base_worker
    assert "base-images" in base_worker
    assert "base-images" not in deployment_worker



def test_mariadb_readiness_uses_image_compatible_admin_client_with_fallback():
    source = (ROOT / "src" / "deployments" / "database" / "mysql.py").read_text(encoding="utf-8")

    helper = source.split("def _mysql_admin_ping(", 1)[1].split(
        "def _mysql_logs_show_final_server_without_temp(", 1
    )[0]
    assert '"mariadb-admin", "mysqladmin"' in helper
    assert '"mysqladmin", "mariadb-admin"' in helper
    assert "executable file not found" in helper
    assert "_mysql_admin_ping(" in source



def test_ready_app_retries_do_not_duplicate_original_task_arguments():
    tasks = (ROOT / "src" / "app_catalog" / "tasks.py").read_text(encoding="utf-8")
    delete = tasks.split("def delete_application_installation", 1)[1].split(
        "def reconcile_application_installations", 1
    )[0]
    cancel = tasks.split("def cancel_application_installation", 1)[1].split(
        "def delete_application_installation", 1
    )[0]
    assert 'kwargs={"instance_id"' not in delete
    assert 'kwargs={"instance_id"' not in cancel


def test_ready_app_deletion_task_is_routed_and_reconciled():
    settings = (ROOT / "src" / "config" / "settings.py").read_text(encoding="utf-8")
    tasks = (ROOT / "src" / "app_catalog" / "tasks.py").read_text(encoding="utf-8")
    assert '"app_catalog.delete_application_installation": {"queue": "operations"}' in settings
    deletion_query = tasks.split("pending_deletions = ApplicationInstance.objects.filter(", 1)[1].split(
        ").only(", 1
    )[0]
    assert "ApplicationStatus.RUNNING" in deletion_query
    assert 'stage="deletion_pending"' in deletion_query
    assert 'name="app_catalog.delete_application_installation"' in tasks
    assert "max_retries=None" in tasks
    assert "pending_deletions = ApplicationInstance.objects.filter(" in tasks
    assert "cleanup_terminal_application()" in tasks


def test_ready_app_deletion_reconciliation_does_not_require_stale_updated_at():
    tasks = (ROOT / "src" / "app_catalog" / "tasks.py").read_text(encoding="utf-8")
    deletion_section = tasks.split(
        "def reconcile_application_installations():", 1
    )[1].split(
        "    # Recover application coordinators whose creation transaction committed",
        1,
    )[0]
    assert 'stage="deletion_pending"' in deletion_section
    assert "cleanup_terminal_application()" in deletion_section
    assert "updated_at__lt=cutoff" not in deletion_section


def test_service_state_manager_invalidates_cache_after_direct_service_updates():
    source = (ROOT / "src" / "deployments" / "core" / "state" / "manager.py").read_text(encoding="utf-8")

    transition = source.split("def transition_service(", 1)[1].split(
        "def transition_deploy(", 1
    )[0]
    activation = source.split("def activate_revision_and_succeed(", 1)[1].split(
        "def transition_deploy_system_terminal(", 1
    )[0]

    assert "transaction.on_commit" in transition
    assert "_invalidate_service_cache" in transition
    assert "transaction.on_commit" in activation


def test_dependency_cancelled_deployments_are_not_labeled_as_user_cancelled_errors():
    executor = (ROOT / "src" / "app_catalog" / "executor.py").read_text(encoding="utf-8")
    state = (ROOT / "src" / "deploy" / "deployment_state.py").read_text(encoding="utf-8")

    failure_section = executor.split("if failed:", 1)[1].split("required_bindings", 1)[0]
    assert "required application service" in failure_section
    assert '"error_message": ""' in failure_section
    assert "Deployment cancelled by the user." in state
    assert 'current.get("status_message")' in state
    assert 'not isinstance(exception, DeploymentCancelled)' in state


def test_lightweight_beat_app_initializes_without_importing_worker_modules():
    from config import beat

    assert beat.app.conf.imports == ()
    assert beat.app.conf.include == ()
    assert "deployments.celery.tasks.dispatch_deployment_event_outbox" in beat.app.conf.beat_schedule[
        "dispatch_deployment_event_outbox"
    ]["task"]


def test_beat_uses_a_lightweight_producer_app_and_keeps_database_scheduler():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    beat = (ROOT / "src" / "config" / "beat.py").read_text(encoding="utf-8")
    assert "config.beat:app" in compose
    assert "django_celery_beat.schedulers:DatabaseScheduler" in compose
    assert '--max-interval' in compose
    assert "fixups=[]" in beat
    assert "imports=()," in beat
    assert "CELERY_IMPORTS=()," in beat
    assert "include=()," in beat


def test_idle_periodic_pulses_are_bounded_and_event_outbox_has_a_hook_fallback():
    settings = (ROOT / "src" / "config" / "settings.py").read_text(encoding="utf-8")
    assert '"dispatch_deployment_event_outbox": {\n        "task": "deployments.celery.tasks.dispatch_deployment_event_outbox",\n        "schedule": 15.0,' in settings
    assert '"ready_app_runtime_supervisor": {\n        "task": "app_catalog.supervise_ready_applications",\n        "schedule": 30.0,' in settings
    assert '"monitor_services_reconciliation": {\n        "task": "deployments.celery.schedules.monitor_services",' in settings
    assert '"schedule": 15.0,' in settings
    event_pipeline = (ROOT / "src" / "deploy" / "event_pipeline.py").read_text(encoding="utf-8")
    assert "transaction.on_commit(schedule_outbox_dispatch)" in event_pipeline
    assert "cache.add(" in event_pipeline
    assert "periodic recovery will retry" in event_pipeline


def test_generic_worker_has_bounded_default_concurrency():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    worker = compose.split("  celery:\n", 1)[1].split("  deployment-worker:\n", 1)[0]
    assert "--pool=prefork" in worker
    assert "--concurrency=${CELERY_WORKER_CONCURRENCY:-1}" in worker

def test_deployment_event_outbox_dispatch_is_scheduled_only_after_durable_insert():
    from types import SimpleNamespace
    from unittest.mock import patch

    from deploy.event_pipeline import DeploymentEventPipeline
    from deployments.core.types import DeploymentEvent

    deployment = SimpleNamespace(
        pk="deployment-id",
        service_id="service-id",
        execution_task_id="",
    )
    with (
        patch("deploy.event_pipeline.DeploymentEventOutbox.objects.create") as create,
        patch("deploy.event_pipeline.transaction.on_commit") as on_commit,
        patch("deploy.event_pipeline.get_channel_layer", return_value=None),
    ):
        pipeline = DeploymentEventPipeline(deployment)
        pipeline.record(
            DeploymentEvent(
                stage="validation",
                message="Queued deployment event",
                level="info",
                progress=1,
                details={},
            )
        )

    create.assert_called_once()
    on_commit.assert_called_once()
    assert on_commit.call_args.args[0].__name__ == "schedule_outbox_dispatch"

def test_event_outbox_does_not_lock_nullable_deployment_outer_join():
    source = (
        ROOT / "src" / "deployments" / "common" / "event_outbox.py"
    ).read_text(encoding="utf-8")
    locked_query = source.split("row = (", 1)[1].split(
        "if row is None:", 1
    )[0]

    assert ".select_for_update()" in locked_query
    assert "select_related" not in locked_query




def test_reconciliation_uses_the_same_context_local_monitor_lease_as_scheduler():
    root = ROOT / "src" / "deployments" / "celery"
    schedules = (root / "schedules.py").read_text(encoding="utf-8")
    reconciliation = (root / "monitoring" / "reconciliation.py").read_text(encoding="utf-8")
    lease = (root / "monitoring" / "lease.py").read_text(encoding="utf-8")

    assert "from .monitoring.lease import _monitor_lease_loss, _monitor_lease_lost" in schedules
    assert "from .lease import _monitor_lease_lost" in reconciliation
    assert "_monitor_lease_loss: ContextVar[threading.Event | None]" in lease
    assert "lease_context = _monitor_lease_loss.set(lease_lost)" in schedules
    assert "_monitor_lease_loss.reset(lease_context)" in schedules


def test_scheduler_keeps_compatibility_exports_for_reconciliation_helpers():
    root = ROOT / "src" / "deployments" / "celery"
    schedules = (root / "schedules.py").read_text(encoding="utf-8")
    reconciliation = (root / "monitoring" / "reconciliation.py").read_text(encoding="utf-8")

    for name in (
        "_reconcile_desired_state",
        "_reconcile_service_runtime",
        "_native_reconciliation_plan",
        "_service_has_active_native_deployment",
        "_reconcile_service_runtime_swarm",
        "_reconcile_base_runtime_builds",
    ):
        assert f"    {name}," in schedules
        assert f"def {name}(" in reconciliation


def _recovery_source():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    return (root / "deployments" / "celery" / "monitoring" / "recovery.py").read_text(
        encoding="utf-8"
    )
