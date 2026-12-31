from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from plans.models import Plan
from services.billing import (
    BillingRuntimeUnavailable,
    RuntimeBillingObservation,
    collect_swarm_billing_observations,
    reconcile_service_billing,
    service_has_start_credit,
)
from services.models import (
    PrivateNetwork,
    Service,
    ServiceBillingConfig,
    ServiceBillingSession,
    ServiceBillingTransaction,
)

User = get_user_model()


class _DockerService:
    def __init__(
        self,
        service_id: str,
        owner_id: str | None,
        *,
        managed=True,
        name: str | None = None,
    ):
        self.id = service_id
        self.name = name or service_id
        labels = {}
        if owner_id:
            labels["passdeployer.service"] = owner_id
            labels["managed-by"] = "django-paas-deployer" if managed else "someone-else"
        self.attrs = {
            "Spec": {
                "Labels": labels,
                "Mode": {"Replicated": {"Replicas": 1}},
            }
        }


class _DockerServices:
    def __init__(self, services):
        self.rows = list(services)
        self.calls = 0

    def list(self):
        self.calls += 1
        return list(self.rows)


class _DockerAPI:
    def __init__(self, tasks):
        self.rows = list(tasks)
        self.calls = 0
        self.last_filters = None

    def tasks(self, filters=None):
        self.calls += 1
        self.last_filters = filters
        return list(self.rows)


class _DockerClient:
    def __init__(self, services, tasks):
        self.services = _DockerServices(services)
        self.api = _DockerAPI(tasks)


def _task(service_id, state, timestamp, desired="running"):
    return {
        "ServiceID": service_id,
        "DesiredState": desired,
        "Status": {"State": state, "Timestamp": timestamp},
    }


class ServiceBillingRuntimeTests(TestCase):
    def test_collector_batches_service_and_task_inventory_and_groups_processes(self):
        owner_id = "00000000-0000-0000-0000-000000000001"
        now = timezone.now()
        stamp = now.isoformat()
        client = _DockerClient(
            [
                _DockerService("docker-web", owner_id),
                _DockerService("docker-worker", owner_id),
                _DockerService("other", "00000000-0000-0000-0000-000000000002"),
                _DockerService("unowned", owner_id, managed=False),
            ],
            [
                _task("docker-web", "shutdown", stamp, desired="shutdown"),
                _task("docker-worker", "running", stamp),
            ],
        )

        observations = collect_swarm_billing_observations(
            client=client,
            observed_at=now,
        )

        self.assertEqual(client.services.calls, 1)
        self.assertEqual(client.api.calls, 1)
        self.assertEqual(
            client.api.last_filters,
            {"service": ["docker-web", "docker-worker", "other"]},
        )
        self.assertEqual(set(observations), {owner_id, "00000000-0000-0000-0000-000000000002"})
        self.assertTrue(observations[owner_id].running)
        self.assertFalse(observations["00000000-0000-0000-0000-000000000002"].running)

    def test_collector_skips_task_query_when_no_owned_services_exist(self):
        client = _DockerClient([], [])

        observations = collect_swarm_billing_observations(
            client=client,
            observed_at=timezone.now(),
        )

        self.assertEqual(observations, {})
        self.assertEqual(client.services.calls, 1)
        self.assertEqual(client.api.calls, 0)

    def test_task_inventory_failure_is_unknown_not_a_stop_snapshot(self):
        owner_id = "00000000-0000-0000-0000-000000000001"

        class BrokenTasks:
            def tasks(self, filters=None):
                raise OSError("task API unavailable")

        client = SimpleNamespace(
            services=_DockerServices([_DockerService("docker-web", owner_id)]),
            api=BrokenTasks(),
        )

        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(client=client)

    def test_running_task_without_timestamp_is_still_counted_as_live(self):
        owner_id = "00000000-0000-0000-0000-000000000001"
        now = timezone.now()
        client = _DockerClient(
            [_DockerService("docker-web", owner_id)],
            [_task("docker-web", "running", None)],
        )

        observation = collect_swarm_billing_observations(
            client=client,
            observed_at=now,
        )[owner_id]

        self.assertTrue(observation.running)
        self.assertEqual(observation.started_at, now)

    def test_collector_uses_terminal_task_timestamp_for_stop_time(self):
        owner_id = "00000000-0000-0000-0000-000000000001"
        now = timezone.now()
        stopped_at = now - timedelta(seconds=8)
        client = _DockerClient(
            [_DockerService("docker-web", owner_id)],
            [_task("docker-web", "shutdown", stopped_at.isoformat(), desired="shutdown")],
        )

        observation = collect_swarm_billing_observations(
            client=client,
            observed_at=now,
        )[owner_id]

        self.assertFalse(observation.running)
        self.assertEqual(observation.stopped_at, stopped_at)

    def test_docker_failure_is_unknown_not_a_stop_snapshot(self):
        class BrokenServices:
            def list(self):
                raise OSError("daemon unreachable")

        client = SimpleNamespace(services=BrokenServices(), api=Mock())
        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(client=client)


class ServiceBillingLedgerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="billing-owner",
            email="billing-owner@example.invalid",
            password="password123",
        )
        self.user.balance = Decimal("100.000")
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
            name="billing-network",
        )
        self.service = Service.objects.create(
            name="billing-service",
            user=self.user,
            plan=self.plan,
            network=self.network,
            status="running",
            desired_state="running",
        )

    def test_uppercase_uuid_ownership_label_maps_to_canonical_service_id(self):
        owner_id = str(__import__("uuid").UUID(str(self.service.pk))).upper()
        now = timezone.now()
        client = _DockerClient(
            [
                _DockerService(
                    "docker-web",
                    owner_id,
                    name=self.service.get_docker_service_name(),
                )
            ],
            [_task("docker-web", "running", now.isoformat())],
        )

        observations = collect_swarm_billing_observations(
            client=client,
            observed_at=now,
        )

        self.assertIn(str(self.service.pk), observations)
        self.assertTrue(observations[str(self.service.pk)].running)

    def test_short_swarm_service_id_is_not_used_to_join_task_history(self):
        docker_service = _DockerService(
            "docker-web",
            str(self.service.pk),
            name=self.service.get_docker_service_name(),
        )
        docker_service.id = ""
        docker_service.short_id = "short-only"
        client = _DockerClient([docker_service], [])

        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(
                client=client,
                observed_at=timezone.now(),
            )

        self.assertEqual(client.api.calls, 0)

    def test_existing_running_service_is_not_billed_before_feature_cutover(self):
        observed_at = timezone.now()
        cutover_at = observed_at - timedelta(seconds=14)
        old_task_start = observed_at - timedelta(days=2)
        config = ServiceBillingConfig.objects.get(key="default")
        config.enabled_at = cutover_at
        config.save(update_fields=["enabled_at"])

        result = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=old_task_start,
                )
            },
            observed_at=observed_at,
        )

        self.user.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        self.assertEqual(session.started_at, cutover_at)
        self.assertEqual(result["charged"], "0.039")
        self.assertEqual(self.user.balance, Decimal("99.961"))

    def test_first_metering_sweep_charges_from_actual_task_start_time(self):
        observed_at = timezone.now()
        task_started_at = observed_at - timedelta(seconds=14)
        result = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=task_started_at,
                )
            },
            observed_at=observed_at,
        )

        self.user.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        ledger = ServiceBillingTransaction.objects.get(service=self.service)

        self.assertEqual(session.started_at, task_started_at)
        self.assertEqual(result["charged"], "0.039")
        self.assertEqual(self.user.balance, Decimal("99.961"))
        self.assertEqual(ledger.usage_seconds, Decimal("14.000000"))

    def test_bills_pro_rata_for_actual_running_duration(self):
        started = timezone.now()
        stopped = started + timedelta(minutes=30)
        reconcile_service_billing(
            observations={str(self.service.pk): RuntimeBillingObservation(running=True)},
            observed_at=started,
        )
        result = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=False,
                    stopped_at=stopped,
                )
            },
            observed_at=stopped + timedelta(seconds=12),
        )

        self.user.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        charge = ServiceBillingTransaction.objects.get(service=self.service)

        self.assertEqual(result["charged"], "5.000")
        self.assertEqual(self.user.balance, Decimal("95.000"))
        self.assertEqual(session.ended_at, stopped)
        self.assertEqual(charge.usage_seconds, Decimal("1800.000000"))
        self.assertEqual(charge.amount, Decimal("5.000"))
        self.assertEqual(charge.balance_after, Decimal("95.000"))

    def test_fractional_cost_is_carried_between_short_poll_intervals(self):
        self.plan.price_per_hour = 1
        self.plan.save(update_fields=["price_per_hour"])
        started = timezone.now()
        observations = {
            str(self.service.pk): RuntimeBillingObservation(running=True)
        }
        reconcile_service_billing(observations=observations, observed_at=started)
        for seconds in range(1, 7):
            reconcile_service_billing(
                observations=observations,
                observed_at=started + timedelta(seconds=seconds),
            )

        self.user.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        self.assertEqual(self.user.balance, Decimal("99.998"))
        self.assertEqual(session.total_charged, Decimal("0.002"))
        self.assertEqual(ServiceBillingTransaction.objects.filter(service=self.service).count(), 2)

    def test_out_of_order_snapshot_cannot_reopen_a_closed_billing_session(self):
        started = timezone.now()
        stopped = started + timedelta(seconds=10)
        stale_observation = started + timedelta(seconds=5)

        reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=started,
                )
            },
            observed_at=started,
        )
        reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=False,
                    stopped_at=stopped,
                )
            },
            observed_at=stopped,
        )

        stale_result = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=started,
                )
            },
            observed_at=stale_observation,
        )

        self.service.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        self.assertEqual(stale_result["opened"], 0)
        self.assertIsNotNone(session.ended_at)
        self.assertEqual(session.started_at, started)
        self.assertEqual(self.service.billing_last_observed_at, stopped)

        restarted_at = stopped + timedelta(seconds=5)
        restarted = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=restarted_at,
                )
            },
            observed_at=restarted_at,
        )
        self.assertEqual(restarted["opened"], 1)
        self.assertEqual(
            ServiceBillingSession.objects.filter(
                service=self.service,
                ended_at__isnull=True,
            ).count(),
            1,
        )

    def test_repeated_observation_does_not_double_charge_same_interval(self):
        started = timezone.now()
        observed = started + timedelta(minutes=6)
        observations = {
            str(self.service.pk): RuntimeBillingObservation(running=True)
        }
        reconcile_service_billing(observations=observations, observed_at=started)
        first = reconcile_service_billing(observations=observations, observed_at=observed)
        second = reconcile_service_billing(observations=observations, observed_at=observed)

        self.user.refresh_from_db()
        self.assertEqual(first["charged"], "1.000")
        self.assertEqual(second["charged"], "0.000")
        self.assertEqual(self.user.balance, Decimal("99.000"))
        self.assertEqual(ServiceBillingTransaction.objects.filter(service=self.service).count(), 1)

    def test_stopping_service_retries_stop_after_dispatch_timeout(self):
        started = timezone.now()
        old_request = started - timedelta(seconds=61)
        Service.objects.filter(pk=self.service.pk).update(
            status="stopping",
            desired_state="stopped",
            lifecycle_generation=12,
            task_id="first-stop-task",
        )
        ServiceBillingSession.objects.create(
            service=self.service,
            started_at=started - timedelta(minutes=1),
            last_billed_at=started,
            hourly_rate=Decimal("10.000"),
            stop_requested_at=old_request,
            stop_task_id="first-stop-task",
        )
        self.user.balance = Decimal("-0.100")
        self.user.save(update_fields=["balance"])

        with patch("services.billing._enqueue_stop_service") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                result = reconcile_service_billing(
                    observations={
                        str(self.service.pk): RuntimeBillingObservation(running=True)
                    },
                    observed_at=started,
                )

        session = ServiceBillingSession.objects.get(service=self.service)
        self.assertEqual(result["stop_requests"], 1)
        self.assertEqual(session.stop_requested_at, started)
        self.assertNotEqual(session.stop_task_id, "first-stop-task")
        enqueue.assert_called_once()

    def test_a_superseded_stop_request_is_rearmed_when_runtime_is_live_again(self):
        started = timezone.now()
        ServiceBillingSession.objects.create(
            service=self.service,
            started_at=started,
            last_billed_at=started,
            hourly_rate=Decimal("10.000"),
            stop_requested_at=started,
            stop_task_id="old-stop-task",
        )
        self.user.balance = Decimal("-0.100")
        self.user.save(update_fields=["balance"])

        with patch("services.billing._enqueue_stop_service") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                result = reconcile_service_billing(
                    observations={
                        str(self.service.pk): RuntimeBillingObservation(running=True)
                    },
                    observed_at=started + timedelta(seconds=1),
                )

        self.service.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        self.assertEqual(result["stop_requests"], 1)
        self.assertEqual(self.service.status, "stopping")
        self.assertEqual(self.service.desired_state, "stopped")
        self.assertNotEqual(session.stop_task_id, "old-stop-task")
        enqueue.assert_called_once()

    def test_insufficient_credit_can_go_negative_and_requests_existing_stop_worker(self):
        self.user.balance = Decimal("0.001")
        self.user.save(update_fields=["balance"])
        started = timezone.now()
        observations = {
            str(self.service.pk): RuntimeBillingObservation(running=True)
        }
        reconcile_service_billing(observations=observations, observed_at=started)

        with patch("services.billing._enqueue_stop_service") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                result = reconcile_service_billing(
                    observations=observations,
                    observed_at=started + timedelta(seconds=2),
                )

        self.user.refresh_from_db()
        self.service.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        ledger = ServiceBillingTransaction.objects.get(service=self.service)

        self.assertEqual(result["stop_requests"], 1)
        self.assertEqual(ledger.amount, Decimal("0.006"))
        self.assertEqual(self.user.balance, Decimal("-0.005"))
        self.assertEqual(self.service.status, "stopping")
        self.assertEqual(self.service.desired_state, "stopped")
        self.assertIsNotNone(session.stop_requested_at)
        enqueue.assert_called_once()

    def test_free_plan_is_not_metered(self):
        self.plan.price_per_hour = 0
        self.plan.save(update_fields=["price_per_hour"])
        now = timezone.now()

        reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(running=True)
            },
            observed_at=now,
        )

        self.assertFalse(ServiceBillingSession.objects.filter(service=self.service).exists())
        self.user.refresh_from_db()
        self.assertEqual(self.user.balance, Decimal("100.000"))

    def test_plan_price_change_keeps_an_open_sessions_rate_snapshot(self):
        started = timezone.now()
        observations = {
            str(self.service.pk): RuntimeBillingObservation(running=True)
        }
        reconcile_service_billing(observations=observations, observed_at=started)

        self.plan.price_per_hour = 20
        self.plan.save(update_fields=["price_per_hour"])

        session = ServiceBillingSession.objects.get(service=self.service)
        self.assertEqual(session.hourly_rate, Decimal("10.000"))

        result = reconcile_service_billing(
            observations=observations,
            observed_at=started + timedelta(seconds=10),
        )
        self.user.refresh_from_db()
        ledger = ServiceBillingTransaction.objects.get(service=self.service)
        self.assertEqual(ledger.hourly_rate, Decimal("10.000"))
        self.assertEqual(result["charged"], "0.028")
        self.assertEqual(self.user.balance, Decimal("99.972"))

    def test_plan_price_change_from_free_to_paid_does_not_backbill_running_service(self):
        config = ServiceBillingConfig.objects.get(key="default")
        config.enabled_at = timezone.now() - timedelta(days=2)
        config.save(update_fields=["enabled_at"])

        self.plan.price_per_hour = 0
        self.plan.save(update_fields=["price_per_hour"])
        self.plan.price_per_hour = 10
        self.plan.save(update_fields=["price_per_hour"])

        self.service.refresh_from_db()
        billing_boundary = self.service.billing_last_observed_at
        self.assertIsNotNone(billing_boundary)

        observed_at = billing_boundary + timedelta(seconds=10)
        old_runtime_start = billing_boundary - timedelta(days=2)
        result = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=old_runtime_start,
                )
            },
            observed_at=observed_at,
        )

        self.user.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        ledger = ServiceBillingTransaction.objects.get(service=self.service)
        self.assertEqual(session.started_at, billing_boundary)
        self.assertEqual(ledger.usage_started_at, billing_boundary)
        self.assertEqual(ledger.usage_seconds, Decimal("10.000000"))
        self.assertEqual(result["charged"], "0.028")
        self.assertEqual(self.user.balance, Decimal("99.972"))

    def test_changing_running_service_plan_sets_a_new_billing_boundary(self):
        config = ServiceBillingConfig.objects.get(key="default")
        config.enabled_at = timezone.now() - timedelta(days=2)
        config.save(update_fields=["enabled_at"])

        new_plan = Plan.objects.create(
            name="Silver",
            platform="docker",
            plan_type="APP",
            max_cpu=2,
            max_ram=1024,
            max_storage=20,
            price_per_hour=20,
            storage_type="SSD",
        )
        self.service.plan = new_plan
        self.service.save(update_fields=["plan"])

        self.service.refresh_from_db()
        billing_boundary = self.service.billing_last_observed_at
        self.assertIsNotNone(billing_boundary)

        observed_at = billing_boundary + timedelta(seconds=10)
        result = reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(
                    running=True,
                    started_at=billing_boundary - timedelta(days=2),
                )
            },
            observed_at=observed_at,
        )

        self.user.refresh_from_db()
        session = ServiceBillingSession.objects.get(service=self.service)
        ledger = ServiceBillingTransaction.objects.get(service=self.service)
        self.assertEqual(session.started_at, billing_boundary)
        self.assertEqual(ledger.hourly_rate, Decimal("20.000"))
        self.assertEqual(ledger.usage_seconds, Decimal("10.000000"))
        self.assertEqual(result["charged"], "0.056")
        self.assertEqual(self.user.balance, Decimal("99.944"))

    def test_start_credit_requires_positive_balance_only_for_paid_plans(self):
        self.user.balance = Decimal("0.000")
        self.user.save(update_fields=["balance"])

        with self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(service_has_start_credit(self.service))

        self.plan.price_per_hour = 0
        self.plan.save(update_fields=["price_per_hour"])
        self.assertTrue(service_has_start_credit(self.service))

    def test_untrusted_managed_service_metadata_does_not_close_billing_session(self):
        started = timezone.now()
        reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(running=True)
            },
            observed_at=started,
        )
        before = ServiceBillingSession.objects.get(
            service=self.service,
            ended_at__isnull=True,
        ).last_billed_at

        client = _DockerClient(
            [
                _DockerService(
                    "docker-web",
                    str(self.service.pk),
                    managed=False,
                    name=self.service.get_docker_service_name(),
                )
            ],
            [],
        )
        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(
                client=client,
                observed_at=started + timedelta(minutes=5),
            )

        session = ServiceBillingSession.objects.get(
            service=self.service,
            ended_at__isnull=True,
        )
        self.user.refresh_from_db()
        self.assertIsNone(session.ended_at)
        self.assertEqual(session.last_billed_at, before)
        self.assertEqual(self.user.balance, Decimal("100.000"))
        self.assertEqual(client.api.calls, 0)

    def test_paid_service_with_stopped_intent_is_still_checked_for_live_docker_runtime(self):
        Service.objects.filter(pk=self.service.pk).update(
            status="stopped",
            desired_state="stopped",
        )
        client = _DockerClient(
            [
                _DockerService(
                    "docker-web",
                    None,
                    name=self.service.get_docker_service_name(),
                )
            ],
            [],
        )

        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(
                client=client,
                observed_at=timezone.now(),
            )

        self.assertEqual(client.api.calls, 0)
        self.user.refresh_from_db()
        self.assertEqual(self.user.balance, Decimal("100.000"))
        self.assertFalse(
            ServiceBillingSession.objects.filter(
                service=self.service,
                ended_at__isnull=True,
            ).exists()
        )

    def test_unlabelled_revision_process_name_is_unknown_even_without_serviceprocess_row(self):
        docker_name = f"{self.service.get_docker_service_name()}-worker"
        client = _DockerClient(
            [_DockerService("docker-worker", None, name=docker_name)],
            [],
        )

        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(
                client=client,
                observed_at=timezone.now(),
            )

        self.assertEqual(client.api.calls, 0)

    def test_unlabelled_service_matching_a_billable_runtime_is_unknown(self):
        client = _DockerClient(
            [
                _DockerService(
                    "docker-web",
                    None,
                    name=self.service.get_docker_service_name(),
                )
            ],
            [],
        )

        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(
                client=client,
                observed_at=timezone.now(),
            )

        self.assertEqual(client.api.calls, 0)

    def test_malformed_or_unknown_swarm_tasks_do_not_close_billing_session(self):
        started = timezone.now()
        reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(running=True)
            },
            observed_at=started,
        )
        before = ServiceBillingSession.objects.get(
            service=self.service,
            ended_at__isnull=True,
        ).last_billed_at

        missing_service_id = {
            "Status": {"State": "running", "Timestamp": started.isoformat()},
        }
        unknown_state = _task(
            "docker-web",
            "running-but-unknown",
            started.isoformat(),
        )

        for malformed_task in (missing_service_id, unknown_state):
            client = _DockerClient(
                [
                    _DockerService(
                        "docker-web",
                        str(self.service.pk),
                        name=self.service.get_docker_service_name(),
                    )
                ],
                [malformed_task],
            )
            with self.subTest(task=malformed_task), self.assertRaises(BillingRuntimeUnavailable):
                reconcile_service_billing(
                    client=client,
                    observed_at=started + timedelta(minutes=5),
                )

        session = ServiceBillingSession.objects.get(
            service=self.service,
            ended_at__isnull=True,
        )
        self.user.refresh_from_db()
        self.assertIsNone(session.ended_at)
        self.assertEqual(session.last_billed_at, before)
        self.assertEqual(self.user.balance, Decimal("100.000"))

    def test_none_swarm_inventory_is_not_treated_as_an_empty_cluster(self):
        class NoneServices:
            def list(self):
                return None

        client = SimpleNamespace(services=NoneServices(), api=Mock())
        with self.assertRaises(BillingRuntimeUnavailable):
            collect_swarm_billing_observations(client=client)

    def test_docker_inventory_failure_does_not_close_or_debit_existing_session(self):
        started = timezone.now()
        reconcile_service_billing(
            observations={
                str(self.service.pk): RuntimeBillingObservation(running=True)
            },
            observed_at=started,
        )
        before = ServiceBillingSession.objects.get(service=self.service).last_billed_at

        class BrokenServices:
            def list(self):
                raise OSError("docker down")

        client = SimpleNamespace(services=BrokenServices(), api=Mock())
        with self.assertRaises(BillingRuntimeUnavailable):
            reconcile_service_billing(client=client, observed_at=started + timedelta(minutes=5))

        session = ServiceBillingSession.objects.get(service=self.service)
        self.user.refresh_from_db()
        self.assertIsNone(session.ended_at)
        self.assertEqual(session.last_billed_at, before)
        self.assertEqual(self.user.balance, Decimal("100.000"))


def test_service_billing_reconciliation_is_registered_periodic_and_routed_to_operations():
    from deployments.celery.tasks import reconcile_service_billing as billing_task

    task_name = "deployments.celery.tasks.reconcile_service_billing"
    scheduled = settings.CELERY_BEAT_SCHEDULE["reconcile_service_runtime_billing"]
    assert billing_task.name == task_name
    assert scheduled["task"] == task_name
    assert scheduled["schedule"] == 15.0
    assert settings.CELERY_TASK_ROUTES[task_name]["queue"] == "operations"

def test_both_deployment_workers_recheck_credit_before_runtime_creation():
    source_root = Path(__file__).resolve().parents[2]
    app_worker = (
        source_root / "deployments" / "celery" / "services" / "deploy_service.py"
    ).read_text("utf-8")
    db_worker = (
        source_root / "deployments" / "celery" / "tasks.py"
    ).read_text("utf-8")

    assert "service_has_start_credit(deploy_item.service)" in app_worker
    assert "service_has_start_credit(service)" in db_worker
    assert db_worker.index("service_has_start_credit(service)") < db_worker.index("DBDeployer().deploy(")


def test_alternative_runtime_start_paths_enforce_prepaid_credit_before_mutation():
    source_root = Path(__file__).resolve().parents[2]
    configuration = (source_root / "services" / "api" / "configuration.py").read_text("utf-8")
    config_patch = configuration.split("class ServiceConfigurationAPIView", 1)[1].split(
        "class ServiceEnvironmentAPIView", 1
    )[0]
    revision_rollback = configuration.split("class ServiceRevisionRollbackAPIView", 1)[1]
    revision_rollback = revision_rollback.split("\nclass ", 1)[0]

    deploy_api = (source_root / "deploy" / "apis.py").read_text("utf-8")
    release_rollback = deploy_api.split("def rollback(self, request, pk=None):", 1)[1].split(
        "def rebuild(self, request, pk=None):", 1
    )[0]

    rollback_worker = (
        source_root / "deployments" / "celery" / "services" / "rollback_service.py"
    ).read_text("utf-8")
    worker_start = rollback_worker.split("def execute(", 1)[1]
    worker_start = worker_start.split("generation =", 1)[0]

    monitor = (source_root / "deployments" / "celery" / "schedules.py").read_text("utf-8")
    monitor_runtime = monitor.split("def _reconcile_service_runtime_swarm", 1)[1].split(
        "def _reconcile_base_runtime_builds", 1
    )[0]

    assert "service_has_start_credit(service)" in config_patch
    assert "service_has_start_credit(service)" in revision_rollback
    assert "service_has_start_credit(service)" in release_rollback
    assert "service_has_start_credit(service)" in worker_start
    assert "service_has_start_credit(service)" in monitor_runtime
    assert monitor_runtime.index("service_has_start_credit(service)") < monitor_runtime.index(
        "ReconciliationExecutor().execute("
    )
    rebuild = deploy_api.split("def rebuild(self, request, pk=None):", 1)[1].split(
        "@action", 1
    )[0]
    assert "service_has_start_credit(service)" in rebuild
    assert rebuild.index("service_has_start_credit(service)") < rebuild.index(
        'SERVICE_STATUS_CHOICES.STOPPING'
    )

