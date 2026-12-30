"""Runtime metering and prepaid-credit enforcement for Docker Swarm services.

The collector uses one Swarm service inventory and one cluster-wide task query
per tick. Billing is per PassDeployer Service (all its processes/replicas are
one billable unit), not per container. Unknown Docker state is never treated
as stopped.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Mapping

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from deployments.core.swarm import SwarmRuntime
from services.models import (
    Service,
    ServiceBillingConfig,
    ServiceBillingSession,
    ServiceBillingTransaction,
)
from users.models import User

logger = logging.getLogger(__name__)

CURRENCY_QUANTUM = Decimal("0.001")
MICROSECONDS_PER_HOUR = Decimal("3600000000")
ZERO = Decimal("0")
BILLING_DB_BATCH_SIZE = 100
KNOWN_SWARM_TASK_STATES = {
    "new",
    "allocated",
    "pending",
    "assigned",
    "accepted",
    "preparing",
    "ready",
    "starting",
    "running",
    "complete",
    "failed",
    "shutdown",
    "rejected",
    "orphaned",
    "remove",
}
STOP_DISPATCH_RETRY_SECONDS = 60


class BillingRuntimeUnavailable(RuntimeError):
    """Docker could not provide a complete, authoritative billing snapshot."""


@dataclass(frozen=True)
class RuntimeBillingObservation:
    """One aggregate observation for a PassDeployer Service."""

    running: bool
    started_at: datetime | None = None
    stopped_at: datetime | None = None


def _decimal(value: Any, default: Decimal = ZERO) -> Decimal:
    try:
        return Decimal(str(value if value is not None else default))
    except (ArithmeticError, TypeError, ValueError):
        return default


def hourly_rate_for_service(service: Service) -> Decimal:
    """Return the service's hourly Toman rate at the current plan revision."""
    raw = _decimal(getattr(getattr(service, "plan", None), "price_per_hour", 0))
    if not raw.is_finite() or raw <= ZERO:
        return ZERO
    return raw.quantize(CURRENCY_QUANTUM, rounding=ROUND_HALF_UP)


def service_has_start_credit(service: Service) -> bool:
    """Free plans are startable; paid plans require a positive owner balance."""
    rate = hourly_rate_for_service(service)
    if rate <= ZERO:
        return True
    with transaction.atomic():
        owner = User.objects.select_for_update().only("balance").get(pk=service.user_id)
        return _decimal(owner.balance) > ZERO


def _aware_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = parse_datetime(value.strip())
    else:
        parsed = None
    if parsed is None or parsed.year <= 1970:
        # Docker may use the zero timestamp for tasks that never acquired a
        # real runtime state. It must not be interpreted as a real stop time.
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _task_state(task: Mapping[str, Any]) -> str:
    status = task.get("Status")
    if not isinstance(status, Mapping):
        raise BillingRuntimeUnavailable(
            "Docker returned a task without a readable Status object."
        )
    state = str(status.get("State") or "").strip().lower()
    if state not in KNOWN_SWARM_TASK_STATES:
        raise BillingRuntimeUnavailable(
            f"Docker returned an unknown Swarm task state: {state or '<empty>'}."
        )
    return state


def collect_swarm_billing_observations(
    *,
    client=None,
    observed_at: datetime | None = None,
) -> dict[str, RuntimeBillingObservation]:
    """Collect all tenant-owned services/tasks with O(1) Docker API calls."""
    observed_at = observed_at or timezone.now()
    try:
        if client is None:
            client = SwarmRuntime().client
        docker_services = client.services.list()
        if docker_services is None:
            raise BillingRuntimeUnavailable(
                "Docker returned no Swarm service inventory; billing state was not changed."
            )
    except BillingRuntimeUnavailable:
        raise
    except Exception as exc:
        raise BillingRuntimeUnavailable(
            "Docker Swarm service inventory could not be collected; billing state was not changed."
        ) from exc

    # Build the set of Service identities whose state is relevant to prepaid
    # metering. Include every paid Service (plus active sessions), even if its
    # desired-state projection says stopped; Docker remains the runtime authority.
    active_session_service_ids = set(
        ServiceBillingSession.objects.filter(ended_at__isnull=True)
        .values_list("service_id", flat=True)
    )
    from django.db.models import Q

    billing_candidates = list(
        Service.objects.filter(
            Q(pk__in=active_session_service_ids)
            | Q(plan__price_per_hour__gt=0)
        )
        .select_related("plan")
        .prefetch_related("processes")
    )
    billing_candidate_ids = {str(service.pk) for service in billing_candidates}
    billing_names: dict[str, str] = {}
    billing_name_bases: list[tuple[str, str]] = []
    for service in billing_candidates:
        base_name = service.get_docker_service_name()
        service_id = str(service.pk)
        billing_name_bases.append((base_name, service_id))
        process_names = [
            str(process.name or "").strip().lower()
            for process in service.processes.all()
            if process.enabled
        ] or ["web"]
        # SwarmRuntime uses the canonical Service name for web and appends
        # "-<process>" for every non-web process. Also retain the base prefix:
        # immutable revision process graphs may contain process names that are
        # not materialized in the mutable ServiceProcess table.
        for process_name in process_names:
            docker_name = (
                base_name
                if process_name == "web"
                else f"{base_name}-{process_name}"
            )
            billing_names[docker_name] = service_id

    def _docker_service_name(docker_service) -> str:
        try:
            direct_name = str(getattr(docker_service, "name", "") or "").strip()
            attrs = getattr(docker_service, "attrs", {}) or {}
            spec = attrs.get("Spec") or {}
            return (direct_name or str(spec.get("Name") or "").strip()).lstrip("/")
        except Exception:
            return ""

    service_ids_by_owner: dict[str, set[str]] = {}
    for docker_service in docker_services or ():
        docker_name = _docker_service_name(docker_service)
        expected_owner_id = billing_names.get(docker_name)
        if expected_owner_id is None and docker_name:
            # Process services from immutable revision snapshots may not exist
            # in ServiceProcess. Their canonical Docker identity still begins
            # with the unique canonical Service name plus "-<process>".
            matching_owner_ids = {
                service_id
                for base_name, service_id in billing_name_bases
                if docker_name.startswith(f"{base_name}-")
            }
            if len(matching_owner_ids) > 1:
                raise BillingRuntimeUnavailable(
                    "A Swarm service name matched more than one billable Service; billing state was not changed."
                )
            if matching_owner_ids:
                expected_owner_id = next(iter(matching_owner_ids))
        try:
            labels = SwarmRuntime._managed_service_labels(docker_service)
            owner_id = next(
                (
                    str(labels.get(key) or "").strip()
                    for key in (
                        "passdeployer.service",
                        "service.id",
                        "io.passdeployer.service",
                    )
                    if str(labels.get(key) or "").strip()
                ),
                "",
            )
            owned = bool(
                owner_id
                and SwarmRuntime.is_owned_service_labels(labels, owner_id)
            )
        except Exception as exc:
            # An unreadable Service record may be one of our live resources.
            # It is unsafe to interpret it as absence and close its billing
            # session, so leave all accounting cursors untouched for this tick.
            raise BillingRuntimeUnavailable(
                "A Swarm service had unreadable ownership metadata; billing state was not changed."
            ) from exc

        if not owned:
            if (
                expected_owner_id is not None
                or owner_id in billing_candidate_ids
            ):
                raise BillingRuntimeUnavailable(
                    "A billable Swarm service could not be proven to belong to its Service; billing state was not changed."
                )
            continue

        # Service primary keys are UUIDs. Normalize Docker labels before using
        # them as database keys so UUID casing cannot make a live service look
        # absent; reject an invalid managed UUID instead of querying with it.
        try:
            owner_id = str(uuid.UUID(owner_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise BillingRuntimeUnavailable(
                "A managed Swarm service had an invalid Service UUID label; billing state was not changed."
            ) from exc

        if (
            expected_owner_id is not None
            and expected_owner_id != owner_id
        ):
            raise BillingRuntimeUnavailable(
                "A Swarm service name conflicts with its ownership labels; billing state was not changed."
            )

        # Docker Task.ServiceID contains the full Service ID. A short ID
        # cannot safely join the task inventory and must not imply "stopped".
        docker_service_id = str(getattr(docker_service, "id", "") or "").strip()
        if not docker_service_id:
            raise BillingRuntimeUnavailable(
                "A managed Swarm service has no readable full Docker service ID; billing state was not changed."
            )
        service_ids_by_owner.setdefault(owner_id, set()).add(docker_service_id)

    # Only request task history for Swarm services owned by this application.
    # This avoids shipping every task in a large cluster to the billing worker.
    managed_service_ids = sorted({
        service_id
        for service_ids in service_ids_by_owner.values()
        for service_id in service_ids
    })
    try:
        docker_tasks = (
            client.api.tasks(filters={"service": managed_service_ids})
            if managed_service_ids
            else ()
        )
        if docker_tasks is None:
            raise BillingRuntimeUnavailable(
                "Docker returned no Swarm task inventory; billing state was not changed."
            )
    except BillingRuntimeUnavailable:
        raise
    except Exception as exc:
        raise BillingRuntimeUnavailable(
            "Docker Swarm task inventory could not be collected; billing state was not changed."
        ) from exc

    tasks_by_service: dict[str, list[Mapping[str, Any]]] = {}
    managed_service_id_set = set(managed_service_ids)
    for task in docker_tasks:
        if not isinstance(task, Mapping):
            raise BillingRuntimeUnavailable(
                "Docker returned a malformed task record; billing state was not changed."
            )
        service_id = str(task.get("ServiceID") or "").strip()
        if not service_id:
            raise BillingRuntimeUnavailable(
                "Docker returned a task without ServiceID; billing state was not changed."
            )
        if service_id not in managed_service_id_set:
            continue
        # Validate state before considering the task as evidence of a stop.
        _task_state(task)
        tasks_by_service.setdefault(service_id, []).append(task)

    terminal_states = {
        "complete", "failed", "shutdown", "rejected", "orphaned", "remove",
    }
    observations: dict[str, RuntimeBillingObservation] = {}
    for owner_id, docker_service_ids in service_ids_by_owner.items():
        service_tasks = [
            task
            for docker_service_id in docker_service_ids
            for task in tasks_by_service.get(docker_service_id, ())
        ]
        # A task that is still physically running remains billable while Swarm
        # drains it, even when its DesiredState has already become shutdown.
        running_tasks = [
            task for task in service_tasks if _task_state(task) == "running"
        ]
        if running_tasks:
            running_timestamps = [
                timestamp
                for task in running_tasks
                for timestamp in [
                    _aware_datetime((task.get("Status") or {}).get("Timestamp"))
                ]
                if timestamp is not None
            ]
            # One Service is billed once, so its session begins when the first
            # process/replica actually entered RUNNING, not when this worker
            # happened to observe it during its periodic sweep. If Docker omits
            # the timestamp, do not misclassify a live task as stopped.
            observations[owner_id] = RuntimeBillingObservation(
                running=True,
                started_at=min(running_timestamps) if running_timestamps else observed_at,
            )
            continue

        terminal_timestamps = [
            timestamp
            for task in service_tasks
            if _task_state(task) in terminal_states
            for timestamp in [
                _aware_datetime((task.get("Status") or {}).get("Timestamp"))
            ]
            if timestamp is not None
        ]
        stopped_at = max(terminal_timestamps) if terminal_timestamps else observed_at
        observations[owner_id] = RuntimeBillingObservation(
            running=False,
            stopped_at=min(stopped_at, observed_at),
        )

    return observations


def _enqueue_stop_service(
    service_id: str,
    lifecycle_generation: int,
    task_id: str,
) -> None:
    """Publish the existing, lifecycle-fenced Swarm stop worker."""
    try:
        from deployments.celery.tasks import stop

        stop.apply_async(
            args=[str(service_id)],
            kwargs={"expected_lifecycle_generation": int(lifecycle_generation)},
            task_id=str(task_id),
            retry=True,
            retry_policy={
                "max_retries": 5,
                "interval_start": 0,
                "interval_step": 0.5,
                "interval_max": 3,
            },
        )
    except Exception:
        # The Service remains STOPPING with desired_state=stopped. The
        # existing lifecycle reconciler is the durable fallback.
        logger.exception(
            "Could not publish insufficient-credit stop for service=%s; lifecycle reconciliation will retry.",
            service_id,
        )


def _request_stop_for_empty_balance(
    service: Service,
    session: ServiceBillingSession,
    *,
    now: datetime,
) -> bool:
    desired_state = str(service.desired_state or "").lower()
    if desired_state == "deleted":
        # Deletion already owns runtime teardown; do not overwrite its intent.
        return False
    if session.stop_requested_at is not None:
        if (
            str(service.status or "").lower() == "stopping"
            and desired_state == "stopped"
        ):
            age = (now - session.stop_requested_at).total_seconds()
            if age < STOP_DISPATCH_RETRY_SECONDS:
                return False
            # A stop task can be lost after publication or exhaust its worker
            # retries. Re-publish with the same lifecycle generation; the
            # StopService advisory lock makes duplicate attempts idempotent.
            generation = int(service.lifecycle_generation or 0)
            task_id = uuid.uuid4().hex
            session.stop_requested_at = now
            session.stop_task_id = task_id
            transaction.on_commit(
                lambda sid=str(service.pk), gen=generation, tid=task_id: _enqueue_stop_service(
                    sid, gen, tid
                )
            )
            return True

        # A newer lifecycle intent may have superseded a previous stop (for
        # example, an internal restart after a top-up). Re-arm billing enforcement.
        session.stop_requested_at = None
        session.stop_task_id = None

    if (
        str(service.status or "").lower() == "stopping"
        and desired_state == "stopped"
    ):
        # The operator may have initiated this stop outside the billing worker.
        # Record it now; if it is lost, the retry window above will re-publish it.
        session.stop_requested_at = now
        session.stop_task_id = str(service.task_id or "")
        return True

    from core.global_settings.config import SERVICE_STATUS_CHOICES
    from deployments.core.state.manager import StateManager
    from services.lifecycle import bump_lifecycle

    generation = bump_lifecycle(service.pk, desired_state="stopped")
    task_id = uuid.uuid4().hex
    StateManager.transition_service(
        service.pk,
        SERVICE_STATUS_CHOICES.STOPPING,
        update_fields={
            "desired_state": "stopped",
            "lifecycle_generation": generation,
            "task_id": task_id,
            "deploy_started": now,
        },
        expected_lifecycle_generation=generation,
    )
    service.status = SERVICE_STATUS_CHOICES.STOPPING
    service.desired_state = "stopped"
    service.lifecycle_generation = generation
    service.task_id = task_id
    session.stop_requested_at = now
    session.stop_task_id = task_id
    transaction.on_commit(
        lambda sid=str(service.pk), gen=generation, tid=task_id: _enqueue_stop_service(
            sid, gen, tid
        )
    )
    return True


def _interval_microseconds(start: datetime, end: datetime) -> int:
    delta = end - start
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


def _settle_batch(
    service_ids: list[str],
    observations: Mapping[str, RuntimeBillingObservation],
    *,
    observed_at: datetime,
    billing_enabled_at: datetime,
) -> dict[str, Any]:
    """Settle a bounded batch with set-based reads and bulk writes."""
    summary = {"opened": 0, "closed": 0, "charged": ZERO, "stop_requests": 0}

    with transaction.atomic():
        services = list(
            Service.objects.select_for_update(of=("self",))
            .select_related("plan")
            .filter(pk__in=service_ids)
            .order_by("pk")
        )
        if not services:
            return summary

        sessions = list(
            ServiceBillingSession.objects.select_for_update()
            .filter(service_id__in=[service.pk for service in services], ended_at__isnull=True)
            .order_by("service_id")
        )
        session_by_service = {str(session.service_id): session for session in sessions}

        # Open missing sessions in one INSERT instead of one database round
        # trip per newly observed service.
        new_sessions = []
        for service in services:
            service_key = str(service.pk)
            observation = observations.get(service_key)
            if (
                observation is None
                or not observation.running
                or service_key in session_by_service
                or (
                    service.billing_last_observed_at is not None
                    and observed_at <= service.billing_last_observed_at
                )
            ):
                continue
            rate = hourly_rate_for_service(service)
            if rate <= ZERO:
                continue
            # First-seen legacy services are billed from the task's actual
            # RUNNING timestamp, never retroactively before runtime existed.
            observed_runtime_start = min(
                observation.started_at or observed_at,
                observed_at,
            )
            # Existing services are never charged for uptime that predates
            # this feature's one-time database cut-over timestamp.
            session_started_at = max(
                observed_runtime_start,
                billing_enabled_at,
                service.billing_last_observed_at or billing_enabled_at,
            )
            new_sessions.append(
                ServiceBillingSession(
                    service=service,
                    started_at=session_started_at,
                    last_billed_at=session_started_at,
                    hourly_rate=rate,
                )
            )
        if new_sessions:
            ServiceBillingSession.objects.bulk_create(new_sessions)
            for session in new_sessions:
                session_by_service[str(session.service_id)] = session
            summary["opened"] += len(new_sessions)

        owner_ids = sorted({service.user_id for service in services}, key=str)
        owners = list(
            User.objects.select_for_update()
            .only("pk", "balance")
            .filter(pk__in=owner_ids)
            .order_by("pk")
        )
        owner_by_id = {owner.pk: owner for owner in owners}

        transactions_to_create: list[ServiceBillingTransaction] = []
        sessions_to_update: dict[Any, ServiceBillingSession] = {}
        owners_to_update: dict[Any, User] = {}
        services_to_update: dict[Any, Service] = {}

        for service in services:
            service_key = str(service.pk)
            observation = observations.get(service_key)
            if observation is None:
                # The inventory query succeeded and this previously billable
                # service is absent: the runtime resource has been removed.
                observation = RuntimeBillingObservation(
                    running=False,
                    stopped_at=observed_at,
                )

            # Tasks from overlapping Celery Beat ticks can arrive out of order.
            # A stale snapshot must never reopen a closed session or move its
            # billing cursor backwards.
            previous_observation = service.billing_last_observed_at
            if previous_observation is not None and observed_at <= previous_observation:
                continue
            service.billing_last_observed_at = observed_at
            services_to_update[service.pk] = service

            session = session_by_service.get(service_key)
            if session is None:
                continue

            owner = owner_by_id.get(service.user_id)
            if owner is None:
                logger.error(
                    "Cannot settle service=%s because owner=%s no longer exists.",
                    service.pk,
                    service.user_id,
                )
                continue

            last_billed_at = session.last_billed_at
            until = observed_at if observation.running else (
                observation.stopped_at or observed_at
            )
            until = min(until, observed_at)
            if until < last_billed_at:
                until = last_billed_at

            elapsed_microseconds = _interval_microseconds(last_billed_at, until)
            accrued = _decimal(session.unbilled_amount)
            if elapsed_microseconds > 0:
                with localcontext() as context:
                    context.prec = 32
                    accrued += (
                        _decimal(session.hourly_rate)
                        * Decimal(elapsed_microseconds)
                        / MICROSECONDS_PER_HOUR
                    )

            charge = accrued.quantize(CURRENCY_QUANTUM, rounding=ROUND_HALF_UP)
            if charge < ZERO:
                charge = ZERO
            if charge > ZERO:
                balance_before = _decimal(owner.balance)
                balance_after = balance_before - charge
                owner.balance = balance_after
                owners_to_update[owner.pk] = owner

                key_material = "|".join(
                    (
                        str(session.pk),
                        last_billed_at.isoformat(),
                        until.isoformat(),
                    )
                )
                idempotency_key = hashlib.sha256(
                    key_material.encode("utf-8")
                ).hexdigest()
                transactions_to_create.append(
                    ServiceBillingTransaction(
                        user=owner,
                        user_id_snapshot=str(owner.pk),
                        service=service,
                        service_id_snapshot=str(service.pk),
                        session=session,
                        amount=charge,
                        balance_before=balance_before,
                        balance_after=balance_after,
                        hourly_rate=session.hourly_rate,
                        usage_started_at=last_billed_at,
                        usage_ended_at=until,
                        usage_seconds=(
                            Decimal(elapsed_microseconds) / Decimal("1000000")
                        ),
                        idempotency_key=idempotency_key,
                    )
                )
                summary["charged"] += charge
                session.total_charged = _decimal(session.total_charged) + charge
                accrued -= charge

            session.unbilled_amount = accrued
            session.last_billed_at = until
            session.updated_at = observed_at
            if not observation.running:
                session.ended_at = until
                summary["closed"] += 1

            if observation.running and _decimal(owner.balance) <= ZERO:
                try:
                    if _request_stop_for_empty_balance(
                        service,
                        session,
                        now=observed_at,
                    ):
                        summary["stop_requests"] += 1
                except Exception:
                    # Do not lose a valid usage debit because a stop projection
                    # hit a transient lifecycle/database error. The next tick
                    # will retry the still-open session.
                    logger.exception(
                        "Could not request an insufficient-credit stop for service=%s.",
                        service.pk,
                    )

            sessions_to_update[session.pk] = session

        if transactions_to_create:
            ServiceBillingTransaction.objects.bulk_create(transactions_to_create)
        if owners_to_update:
            User.objects.bulk_update(list(owners_to_update.values()), ["balance"])
        if services_to_update:
            Service.objects.bulk_update(
                list(services_to_update.values()),
                ["billing_last_observed_at"],
            )
        if sessions_to_update:
            ServiceBillingSession.objects.bulk_update(
                list(sessions_to_update.values()),
                [
                    "unbilled_amount",
                    "last_billed_at",
                    "ended_at",
                    "total_charged",
                    "stop_requested_at",
                    "stop_task_id",
                    "updated_at",
                ],
            )
        if owners_to_update:
            def invalidate_admin_user_balance_cache():
                try:
                    from core.app_cache import invalidate_all_users_admin

                    invalidate_all_users_admin()
                except Exception:
                    logger.exception("Could not invalidate admin user balance cache after billing.")

            transaction.on_commit(invalidate_admin_user_balance_cache)

    return summary


def reconcile_service_billing(
    *,
    client=None,
    observations: dict[str, RuntimeBillingObservation] | None = None,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Meter Swarm service groups, debit account credit, and request stops."""
    observed_at = observed_at or timezone.now()
    if observations is None:
        # Complete Docker observation happens before opening a database
        # transaction. A partial/failed inventory never closes any session.
        observations = collect_swarm_billing_observations(
            client=client,
            observed_at=observed_at,
        )

    active_session_ids = set(
        ServiceBillingSession.objects.filter(ended_at__isnull=True)
        .values_list("service_id", flat=True)
    )
    observations = {str(service_id): observation for service_id, observation in observations.items()}
    # A migration-created singleton makes billing cut-over stable across worker
    # restarts. If it is unexpectedly absent, start billing now rather than
    # retroactively charging uptime before this reconciliation.
    billing_enabled_at = (
        ServiceBillingConfig.objects
        .filter(key="default")
        .values_list("enabled_at", flat=True)
        .first()
        or observed_at
    )
    service_ids = sorted(
        {str(service_id) for service_id in active_session_ids}
        | set(observations),
    )
    summary = {
        "status": "ok",
        "observed_services": len(observations),
        "active_sessions": len(active_session_ids),
        "opened": 0,
        "closed": 0,
        "charged": ZERO,
        "stop_requests": 0,
    }
    for start in range(0, len(service_ids), BILLING_DB_BATCH_SIZE):
        batch_ids = service_ids[start:start + BILLING_DB_BATCH_SIZE]
        batch = _settle_batch(
            batch_ids,
            observations,
            observed_at=observed_at,
            billing_enabled_at=billing_enabled_at,
        )
        summary["opened"] += batch["opened"]
        summary["closed"] += batch["closed"]
        summary["charged"] += batch["charged"]
        summary["stop_requests"] += batch["stop_requests"]

    summary["charged"] = str(summary["charged"].quantize(CURRENCY_QUANTUM))
    return summary
