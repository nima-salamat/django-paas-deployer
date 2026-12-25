"""Read-only observations of Docker Swarm runtime process groups."""

from __future__ import annotations

import logging

from deploy.models import Deploy
from services.models import Service
from deployments.core.db_deployer import DB_PLATFORMS
from deployments.core.runtime_graph import ServiceRuntimeGraph

logger = logging.getLogger(__name__)

SWARM_TRANSIENT_TASK_STATES = frozenset({
    "new", "pending", "assigned", "accepted",
    "preparing", "ready", "starting", "running",
})
SWARM_TERMINAL_TASK_STATES = frozenset({
    "failed", "rejected", "shutdown", "orphaned",
})

def _swarm_has_terminal_runtime_failure(state) -> bool:
    """True only when Swarm has no active restart/update path left."""
    if state is None:
        return True
    update_state = str(getattr(state, "update_state", "") or "").lower()
    if update_state in {"updating", "rollback_started", "rollback_paused"}:
        return False
    if update_state == "rollback_completed":
        return True

    desired = [
        task for task in (getattr(state, "tasks", ()) or ())
        if str(getattr(task, "desired_state", "") or "").lower() == "running"
    ]
    if not desired:
        # A desired-one service with an on-failure/any restart policy may be in
        # the gap between task attempts. Let Swarm create its replacement.
        restart_condition = str(
            getattr(state, "restart_condition", "") or ""
        ).lower()
        if restart_condition in {"on-failure", "any"}:
            return False
        return state.replicas_desired > 0

    if any(
        str(getattr(task, "state", "") or "").lower() in SWARM_TRANSIENT_TASK_STATES
        for task in desired
    ):
        return False

    if (
        str(getattr(state, "restart_condition", "") or "").lower()
        in {"on-failure", "any"}
        and any(
            str(getattr(task, "state", "") or "").lower() in SWARM_TERMINAL_TASK_STATES
            for task in desired
        )
    ):
        # The desired replica has a restart policy and a failed task is
        # present. Treat the interval before the replacement as a transient
        # runtime condition; once MaxAttempts is exhausted Swarm removes the
        # desired-running task and the no-desired branch above becomes terminal.
        return False

    return all(
        str(getattr(task, "state", "") or "").lower() in SWARM_TERMINAL_TASK_STATES
        for task in desired
    )

def _expected_swarm_process_replicas(
    service: Service,
    deploy: Deploy | None = None,
) -> dict[str, int] | None:
    """Resolve the process names and replica counts required by the immutable revision.

    Swarm's current desired replica count is not the application's desired
    configuration. Comparing running==Swarm desired alone can hide an
    accidental scale-down (for example, a revision requires 3 web replicas
    but the Swarm service was manually reduced to 1/1).
    """
    revision = (
        getattr(deploy, "revision", None)
        if deploy is not None
        else None
    ) or getattr(service, "active_revision", None)
    if revision is None:
        return {}

    try:
        graph = ServiceRuntimeGraph.from_revision(revision)
        base_name = str(service.get_docker_service_name())
        platform = str(
            getattr(getattr(service, "plan", None), "platform", "") or ""
        ).strip().lower()
        is_database_service = platform in DB_PLATFORMS

        expected: dict[str, int] = {}
        for process in (getattr(graph, "processes", ()) or ()):
            if not bool(getattr(process, "enabled", True)):
                continue
            process_name = str(getattr(process, "name", "") or "web").strip().lower()
            process_type = str(getattr(process, "process_type", "") or "").strip().lower()
            is_database_process = (
                is_database_service
                or process_type == "database"
            )
            runtime_name = (
                base_name
                if process_name == "web" or is_database_process
                else f"{base_name}-{process_name}"
            )
            replicas = int(getattr(process, "replicas", 1) or 1)
            if replicas < 1:
                raise ValueError(
                    f"Enabled process {process_name!r} has invalid replica count {replicas}."
                )
            expected[runtime_name] = replicas
        if not expected:
            raise ValueError("The immutable revision contains no enabled runtime processes.")
        return expected
    except Exception:
        logger.warning(
            "Could not derive the expected Swarm process graph for service=%s; "
            "runtime observations cannot prove configuration convergence.",
            service.pk,
            exc_info=True,
        )
        return None


def _swarm_process_group_health(
    runtime,
    service: Service,
    deploy: Deploy | None = None,
) -> tuple[bool, bool, list[dict]]:
    """Observe every managed process service and all of its desired replicas.

    The service-level runtime is a process graph, not necessarily a single
    Swarm service. A deployment is ready only when every managed process has
    all desired replicas running. API inspection failures are observations
    of unknown state, never proof that a process has failed.
    """
    try:
        names = runtime.service_names_for_service(str(service.pk))
    except Exception:
        logger.warning(
            "Could not enumerate Swarm process services for service=%s.",
            service.pk,
            exc_info=True,
        )
        return False, False, []

    expected = _expected_swarm_process_replicas(service, deploy)
    if expected is None:
        return False, False, [{
            "name": service.get_docker_service_name(),
            "configuration_unknown": True,
            "ready": False,
            "terminal_failure": False,
        }]
    if expected:
        missing_names = sorted(set(expected) - set(names))
        unexpected_names = sorted(set(names) - set(expected))
    else:
        missing_names = []
        unexpected_names = []
    names_to_inspect = sorted(set(names) | set(expected))
    if not names_to_inspect:
        names_to_inspect = [service.get_docker_service_name()]

    ready = not missing_names and not unexpected_names
    terminal_failure = False
    observations = []
    for name in names_to_inspect:
        try:
            state = runtime.inspect_service(name)
        except Exception:
            logger.warning(
                "Could not inspect Swarm process service %s for service=%s.",
                name,
                service.pk,
                exc_info=True,
            )
            return False, False, observations

        if state is None:
            ready = False
            observations.append({
                "name": str(name),
                "missing": True,
                "replicas_expected": expected.get(str(name)),
                "terminal_failure": False,
                "ready": False,
                "unexpected_process": str(name) in unexpected_names,
            })
            continue

        desired = int(getattr(state, "replicas_desired", 0) or 0)
        running = int(getattr(state, "replicas_running", 0) or 0)
        expected_replicas = expected.get(str(name))
        healthcheck_configured = bool(getattr(state, "healthcheck_configured", False))
        healthy = sum(
            1
            for task in (getattr(state, "tasks", ()) or ())
            if str(getattr(task, "health_status", "") or "").lower() == "healthy"
        )
        process_ready = (
            desired > 0
            and running == desired
            and (expected_replicas is None or desired == expected_replicas)
            and (not healthcheck_configured or healthy >= desired)
            and str(name) not in unexpected_names
        )
        ready = ready and process_ready
        failed = _swarm_has_terminal_runtime_failure(state)
        terminal_failure = terminal_failure or failed
        observations.append({
            "name": str(name),
            "replicas_desired": desired,
            "replicas_expected": expected_replicas,
            "replicas_running": running,
            "unexpected_process": str(name) in unexpected_names,
            "healthcheck_configured": healthcheck_configured,
            "healthy_replicas": healthy,
            "ready": process_ready,
            "terminal_failure": failed,
            "update_state": getattr(state, "update_state", None),
        })
    return ready, terminal_failure, observations


