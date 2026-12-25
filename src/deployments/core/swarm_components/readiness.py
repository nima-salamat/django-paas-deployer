"""Readiness policy for applied Swarm services."""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, TYPE_CHECKING

from deployments.common.exceptions import DeploymentError, FailureCertainty
from deployments.core.swarm_compiler import _validate_service_name
from deployments.runtime.execution_contract import RuntimeExecutionContract

if TYPE_CHECKING:
    from deployments.core.swarm import SwarmServiceState



class SwarmReadiness:
    """Verify Swarm service readiness using injected observation boundaries."""


    def wait_ready(
        self,
        name: str,
        *,
        timeout: float = 60.0,
        expected_image: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        expected_runtime_contract: RuntimeExecutionContract | None = None,
        provenance: Mapping[str, Any] | None = None,
        client,
        inspect_service,
        diagnostics,
        monotonic,
        sleep,
    ) -> SwarmServiceState:
        """Wait until a Swarm service is running and, when configured, healthy."""
        deadline = monotonic() + float(timeout)
        latest = None
        rollback_states = {
            "rollback_started",
            "rollback_paused",
            "rollback_completed",
        }
        while monotonic() < deadline:
            if cancel_check is not None and cancel_check():
                raise DeploymentError(
                    "Swarm readiness was cancelled.",
                    stage="swarm_startup",
                    code="SWARM_OPERATION_CANCELLED",
                    user_message="Deployment readiness was cancelled.",
                    details={"service": name},
                )
            latest = inspect_service(name)
            if latest is None:
                raise DeploymentError(
                    f"Swarm service {name!r} disappeared during deployment.",
                    stage="swarm_startup",
                    code="SWARM_SERVICE_MISSING",
                )

            if expected_image and latest.update_state in rollback_states:
                service_logs = diagnostics._service_logs_for_failure(name)
                technical = (
                    f"Swarm service {name!r} rolled back from the requested image. "
                    f"update_state={latest.update_state!r}; "
                    f"update_message={latest.update_message or ''!r}; "
                    f"expected_image={expected_image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"service_logs={service_logs[-12000:]}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_UPDATE_ROLLED_BACK",
                    user_message="The Swarm service failed to start the new application version and was rolled back.",
                    technical_message=technical,
                    details={
                        "service": name,
                        "update_state": latest.update_state,
                        "update_message": latest.update_message,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "service_logs": service_logs[-12000:],
                    },
                )

            contract_failure = diagnostics._runtime_contract_failure(
                name,
                contract=expected_runtime_contract,
                expected_image=expected_image,
                provenance=provenance,
            )
            if contract_failure is not None:
                raise contract_failure
            if (
                expected_image
                and latest.service_image
                and latest.service_image != expected_image
                and latest.update_state not in rollback_states
            ):
                service_logs = diagnostics._service_logs_for_failure(name)
                technical = (
                    f"Swarm service {name!r} changed its task image while deployment "
                    f"was waiting for readiness. expected_image={expected_image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"update_state={latest.update_state!r}; "
                    f"service_logs={service_logs[-12000:]}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_SERVICE_SPEC_CHANGED",
                    user_message="The Swarm service changed while the deployment was starting it.",
                    technical_message=technical,
                    details={
                        "service": name,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "update_state": latest.update_state,
                        "service_logs": service_logs[-12000:],
                    },
                )

            # The service spec is validated against expected_image above. Do not
            # compare task image strings literally: Swarm may resolve a mutable
            # repo:tag into a digest-qualified task reference.
            running = [
                task for task in latest.tasks
                if task.state.lower() == "running"
                and task.desired_state.lower() == "running"
            ]
            desired = latest.replicas_desired
            if desired > 0 and len(running) >= desired:
                if latest.healthcheck_configured:
                    healthy_count = sum(
                        1 for task in running
                        if (task.health_status or "").lower() == "healthy"
                    )
                    if healthy_count >= desired:
                        return latest
                    if any((task.health_status or "").lower() == "unhealthy" for task in running):
                        service_logs = diagnostics._service_logs_for_failure(name)
                        technical = (
                            f"Swarm tasks are running but one or more are unhealthy: "
                            f"healthy={healthy_count}/{desired}; service={name!r}; "
                            f"service_logs={service_logs[-12000:]}"
                        )
                        raise DeploymentError(
                            technical,
                            stage="swarm_startup",
                            code="SWARM_HEALTHCHECK_FAILED",
                            user_message="One or more Swarm replicas failed their configured healthcheck.",
                            technical_message=technical,
                            details={
                                "replicas_desired": desired,
                                "replicas_running": len(running),
                                "healthy_replicas": healthy_count,
                                "service_logs": service_logs[-12000:],
                            },
                        )
                else:
                    return latest

            desired_running = [
                task for task in latest.tasks
                if task.desired_state.lower() == "running"
            ]
            terminal = [
                task for task in latest.tasks
                if task.state.lower() in {
                    "complete", "shutdown", "dead", "orphaned", "failed", "rejected"
                }
            ]
            active = [
                task for task in desired_running
                if task.state.lower() in {
                    "new",
                    "pending",
                    "assigned",
                    "accepted",
                    "preparing",
                    "ready",
                    "starting",
                    "running",
                }
            ]
            update_in_progress = str(latest.update_state or "").lower() in {
                "updating",
                "rollback_started",
                "rollback_paused",
            }

            # A terminal task whose DesiredState is already shutdown is still
            # evidence that the only task Swarm had for the desired service
            # lifecycle has died/replaced. The previous implementation filtered
            # terminal tasks down to DesiredState=running and then waited for the
            # full timeout when Swarm had no replacement task. That hid the real
            # failure and made WordPress/Apache shutdowns look like a hang.
            restartable_failure = (
                str(latest.restart_condition or "").lower() in {"on-failure", "any"}
                and any(
                    task.state.lower() in {"failed", "rejected"}
                    for task in terminal
                )
            )
            # With an automatic restart policy, a failed task is not a
            # terminal service failure while Swarm still desires replicas.
            # Replacement scheduling can take longer than a fixed grace
            # window (for example while a node is under resource pressure).
            # Keep observing until a replacement becomes active or the
            # overall readiness deadline expires; only then report failure.
            restartable_replacement_pending = (
                restartable_failure
                and not active
                and not running
                and desired > 0
                and not update_in_progress
            )
            if restartable_replacement_pending:
                sleep(1)
                continue
            terminal_without_replacement = (
                terminal
                and not active
                and not running
                and desired > 0
                and not update_in_progress
            )
            service_scaled_to_zero = (
                desired <= 0
                and not active
                and not running
                and not update_in_progress
                and bool(latest.tasks)
            )

            if terminal_without_replacement or service_scaled_to_zero:
                task = (
                    max(
                        terminal,
                        key=lambda item: str(item.status_timestamp or ""),
                    )
                    if terminal
                    else latest.tasks[-1]
                )
                service_logs = diagnostics._service_logs_for_failure(name)
                exit_code = None
                status_attrs = {}
                runtime_command = None
                runtime_args = None
                try:
                    service = client.services.get(_validate_service_name(name))
                    service_spec = (service.attrs or {}).get("Spec") or {}
                    container_spec = (
                        (service_spec.get("TaskTemplate") or {}).get("ContainerSpec")
                        or {}
                    )
                    runtime_command = container_spec.get("Command")
                    runtime_args = container_spec.get("Args")
                    raw_tasks = service.tasks() or []
                    for raw in raw_tasks:
                        if str(raw.get("ID") or "") != str(task.task_id):
                            continue
                        status_attrs = raw.get("Status") or {}
                        break
                    exit_code = (status_attrs.get("ContainerStatus") or {}).get("ExitCode")
                except Exception:
                    pass

                contract_failure = diagnostics._runtime_contract_failure(
                    name,
                    contract=expected_runtime_contract,
                    expected_image=expected_image,
                    provenance=provenance,
                )
                if contract_failure is not None:
                    contract_failure.details = {
                        **contract_failure.details,
                        "task_id": task.task_id,
                        "state": task.state,
                        "desired_state": task.desired_state,
                        "container_id": task.container_id,
                        "exit_code": exit_code,
                    }
                    raise contract_failure

                task_diagnostics = diagnostics._task_container_diagnostics(task)
                if exit_code is None:
                    exit_code = task_diagnostics.get("exit_code")
                if exit_code is None:
                    exit_code = getattr(task, "exit_code", None)
                if exit_code is None:
                    match = re.search(
                        r"non-zero exit\s*\((\d+)\)",
                        str(task.error or task.message or ""),
                        flags=re.IGNORECASE,
                    )
                    if match:
                        exit_code = int(match.group(1))
                task_logs = diagnostics._task_logs_for_failure(task)
                evidence_logs = task_logs if str(task_logs or "").strip() else service_logs
                startup_failure = diagnostics._startup_process_failure(
                    service_name=name,
                    task_id=task.task_id,
                    exit_code=exit_code,
                    task_diagnostics=task_diagnostics,
                    service_logs=service_logs,
                    task_logs=task_logs,
                    expected_image=expected_image,
                    task_error=task.error,
                    task_message=task.message,
                    provenance=provenance,
                )
                if startup_failure is not None:
                    raise startup_failure

                code = (
                    "SWARM_SERVICE_SCALED_TO_ZERO"
                    if service_scaled_to_zero
                    else "SWARM_TASK_TERMINATED"
                )
                user_message = (
                    "The Swarm service was scaled to zero before the deployment became ready."
                    if service_scaled_to_zero
                    else "The Swarm task terminated before the service became ready."
                )
                log_source = (
                    "task_container" if str(task_logs or "").strip()
                    else "service_fallback"
                )
                try:
                    from deploy.event_pipeline import sanitize
                    safe_log_evidence = sanitize(evidence_logs[-12000:])
                except Exception:
                    safe_log_evidence = "[log excerpt withheld: sanitization unavailable]"
                technical = (
                    f"Swarm readiness ended before a running task was available: "
                    f"service={name!r}; task_id={task.task_id}; state={task.state}; "
                    f"desired_state={task.desired_state}; exit_code={exit_code!r}; "
                    f"node={task.node_name or task.node_id or ''}; "
                    f"container_id={task.container_id or ''}; "
                    f"replicas_desired={latest.replicas_desired}; "
                    f"replicas_running={latest.replicas_running}; "
                    f"runtime_command={runtime_command!r}; runtime_args={runtime_args!r}; "
                    f"expected_image={expected_image!r}; task_image={task.image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"update_state={latest.update_state!r}; "
                    f"update_message={latest.update_message or ''!r}; "
                    f"log_evidence_source={log_source!r}; task_logs={safe_log_evidence}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code=code,
                    user_message=user_message,
                    technical_message=technical,
                    details={
                        "task_id": task.task_id,
                        "state": task.state,
                        "desired_state": task.desired_state,
                        "exit_code": exit_code,
                        "node_id": task.node_id,
                        "node_name": task.node_name,
                        "container_id": task.container_id,
                        "task_image": task.image,
                        "replicas_desired": latest.replicas_desired,
                        "replicas_running": latest.replicas_running,
                        "runtime_command": runtime_command,
                        "runtime_args": runtime_args,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "update_state": latest.update_state,
                        "update_message": latest.update_message,
                        "task_diagnostics": task_diagnostics,
                        "task_logs": task_logs[-12000:],
                        "log_evidence_source": log_source,
                        "service_logs": service_logs[-12000:],
                    },
                )

            failed = [
                task for task in latest.tasks
                if task.state.lower() in {"failed", "rejected"}
            ]
            if (
                failed
                and not restartable_failure
                and not update_in_progress
                and not active
            ):
                task = max(
                    failed,
                    key=lambda item: str(item.status_timestamp or ""),
                )
                task_detail = task.error or task.message or task.state
                service_logs = diagnostics._service_logs_for_failure(name)
                contract_failure = diagnostics._runtime_contract_failure(
                    name,
                    contract=expected_runtime_contract,
                    expected_image=expected_image,
                    provenance=provenance,
                )
                if contract_failure is not None:
                    raise contract_failure
                task_diagnostics = diagnostics._task_container_diagnostics(task)
                exit_code = task_diagnostics.get("exit_code")
                if exit_code is None:
                    exit_code = task.exit_code
                if exit_code is None:
                    match = re.search(
                        r"non-zero exit\s*\((\d+)\)",
                        str(task.error or task.message or ""),
                        flags=re.IGNORECASE,
                    )
                    if match:
                        exit_code = int(match.group(1))
                        task_diagnostics["exit_code"] = exit_code
                task_logs = diagnostics._task_logs_for_failure(task)
                startup_failure = diagnostics._startup_process_failure(
                    service_name=name,
                    task_id=task.task_id,
                    exit_code=exit_code,
                    task_diagnostics=task_diagnostics,
                    service_logs=service_logs,
                    task_logs=task_logs,
                    expected_image=expected_image,
                    task_error=task.error,
                    task_message=task.message,
                    provenance=provenance,
                )
                if startup_failure is not None:
                    raise startup_failure
                log_evidence = task_logs if str(task_logs or "").strip() else service_logs
                try:
                    from deploy.event_pipeline import sanitize
                    safe_log_evidence = sanitize(log_evidence[-4000:])
                except Exception:
                    safe_log_evidence = "[log excerpt withheld: sanitization unavailable]"
                technical = (
                    f"Swarm task failed: {task_detail}; "
                    f"task_id={task.task_id}; node={task.node_name or task.node_id or ''}; "
                    f"container_id={task.container_id or ''}; exit_code={exit_code!r}; "
                    f"oom_killed={task_diagnostics.get('oom_killed')!r}; "
                    f"memory_limit_bytes={task_diagnostics.get('memory_limit_bytes')!r}; "
                    f"container_error={task_diagnostics.get('error') or ''!r}; "
                    f"expected_image={expected_image!r}; task_image={task.image!r}; "
                    f"service_image={latest.service_image!r}; "
                    f"update_state={latest.update_state!r}; "
                    f"update_message={latest.update_message or ''!r}; "
                    f"task_logs={safe_log_evidence}"
                )
                raise DeploymentError(
                    technical,
                    stage="swarm_startup",
                    code="SWARM_TASK_FAILED",
                    user_message="The Swarm task failed to start. Review deployment diagnostics for the application error.",
                    technical_message=technical,
                    details={
                        "task_id": task.task_id,
                        "desired_state": task.desired_state,
                        "state": task.state,
                        "status_timestamp": task.status_timestamp,
                        "node_id": task.node_id,
                        "node_name": task.node_name,
                        "container_id": task.container_id,
                        "exit_code": exit_code,
                        "error": task.error,
                        "message": task.message,
                        "task_image": task.image,
                        "expected_image": expected_image,
                        "service_image": latest.service_image,
                        "update_state": latest.update_state,
                        "update_message": latest.update_message,
                        "task_diagnostics": task_diagnostics,
                        "task_logs": task_logs[-12000:],
                        "log_evidence_source": (
                            "task_container" if str(task_logs or "").strip()
                            else "service_fallback"
                        ),
                        "service_logs": service_logs[-12000:],
                    },
                )
            sleep(1)

        final_contract_failure = diagnostics._runtime_contract_failure(
            name,
            contract=expected_runtime_contract,
            expected_image=expected_image,
            provenance=provenance,
        )
        if final_contract_failure is not None:
            raise final_contract_failure

        final_exit_failure = None
        final_active_tasks = [
            task for task in (latest.tasks if latest else ())
            if task.desired_state.lower() == "running"
            and task.state.lower() in {
                "new", "pending", "assigned", "accepted",
                "preparing", "ready", "starting", "running",
            }
        ]
        final_failed_tasks = [
            task for task in (latest.tasks if latest else ())
            if task.state.lower() in {"failed", "rejected"}
        ]
        # Historical failed tasks are useful context, but must not be promoted
        # to the cause when a newer desired task is still pending or running.
        if not final_active_tasks and final_failed_tasks:
            final_task = max(
                final_failed_tasks,
                key=lambda item: str(item.status_timestamp or ""),
            )
            diagnostics = diagnostics._task_container_diagnostics(final_task)
            task_logs = diagnostics._task_logs_for_failure(final_task)
            final_exit_failure = diagnostics._startup_process_failure(
                service_name=name,
                task_id=final_task.task_id,
                exit_code=diagnostics.get("exit_code") or final_task.exit_code,
                task_diagnostics=diagnostics,
                service_logs=diagnostics._service_logs_for_failure(name),
                task_logs=task_logs,
                expected_image=expected_image,
                task_error=final_task.error,
                task_message=final_task.message,
                provenance=provenance,
            )
        if final_exit_failure is not None:
            raise final_exit_failure

        # Once readiness has expired, a failed task with no active desired
        # replacement is the concrete cause, even if Swarm's UpdateStatus had
        # temporarily remained "updating". Do not downgrade that evidence to
        # a generic readiness timeout.
        if not final_active_tasks and final_failed_tasks:
            final_task = max(
                final_failed_tasks,
                key=lambda item: str(item.status_timestamp or ""),
            )
            final_diagnostics = diagnostics._task_container_diagnostics(final_task)
            final_task_logs = diagnostics._task_logs_for_failure(final_task)
            final_service_logs = diagnostics._service_logs_for_failure(name)
            final_log_evidence = (
                final_task_logs if str(final_task_logs or "").strip()
                else final_service_logs
            )
            try:
                from deploy.event_pipeline import sanitize
                safe_task_error = sanitize(final_task.error or final_task.message or final_task.state)
                safe_container_error = sanitize(final_diagnostics.get("error") or "")
                safe_log_evidence = sanitize(final_log_evidence[-12000:])
            except Exception:
                safe_task_error = "[task error withheld: sanitization unavailable]"
                safe_container_error = "[container error withheld: sanitization unavailable]"
                safe_log_evidence = "[log excerpt withheld: sanitization unavailable]"
            generic_failure = (
                f"Swarm task failed after readiness deadline: "
                f"service={name!r}; task_id={final_task.task_id}; "
                f"state={final_task.state}; desired_state={final_task.desired_state}; "
                f"exit_code={final_diagnostics.get('exit_code') or final_task.exit_code!r}; "
                f"node={final_task.node_name or final_task.node_id or ''}; "
                f"container_id={final_task.container_id or ''}; "
                f"oom_killed={final_diagnostics.get('oom_killed')!r}; "
                f"memory_limit_bytes={final_diagnostics.get('memory_limit_bytes')!r}; "
                f"task_error={safe_task_error!r}; "
                f"container_error={safe_container_error!r}; "
                f"log_evidence_source={'task_container' if str(final_task_logs or '').strip() else 'service_fallback'!r}; "
                f"task_logs={safe_log_evidence}"
            )
            raise DeploymentError(
                generic_failure,
                stage="swarm_startup",
                code="SWARM_TASK_FAILED",
                user_message=(
                    "The Swarm task failed and no replacement became ready before "
                    "the startup deadline. Review the exact task diagnostics."
                ),
                technical_message=generic_failure,
                certainty=FailureCertainty.OBSERVED,
                details={
                    "task_id": final_task.task_id,
                    "state": final_task.state,
                    "desired_state": final_task.desired_state,
                    "status_timestamp": final_task.status_timestamp,
                    "node_id": final_task.node_id,
                    "node_name": final_task.node_name,
                    "container_id": final_task.container_id,
                    "exit_code": final_diagnostics.get("exit_code") or final_task.exit_code,
                    "task_error": safe_task_error,
                    "container_error": safe_container_error,
                    "task_diagnostics": final_diagnostics,
                    "task_logs": safe_log_evidence,
                    "log_evidence_source": (
                        "task_container" if str(final_task_logs or "").strip()
                        else "service_fallback"
                    ),
                    "service_logs": sanitize(final_service_logs[-12000:])
                    if "sanitize" in locals() else "[log excerpt withheld]",
                    "replicas_desired": latest.replicas_desired if latest else None,
                    "replicas_running": latest.replicas_running if latest else None,
                    "update_state": latest.update_state if latest else None,
                    "update_message": latest.update_message if latest else None,
                },
            )

        task_summary = [
            {
                "task_id": task.task_id,
                "desired_state": task.desired_state,
                "state": task.state,
                "node_name": task.node_name,
                "node_id": task.node_id,
                "error": task.error,
                "message": task.message,
                "image": task.image,
                "health_status": task.health_status,
                "status_timestamp": task.status_timestamp,
            }
            for task in (latest.tasks if latest else ())
        ]
        concise_tasks = "; ".join(
            (
                f"{item['state']}/{item['desired_state']}"
                f" node={item['node_name'] or item['node_id'] or '-'}"
                f" error={item['error'] or item['message'] or '-'}"
            )
            for item in task_summary
        )
        service_logs = diagnostics._service_logs_for_failure(name)
        task_diagnostics = [
            diagnostics._task_container_diagnostics(task)
            for task in (latest.tasks if latest else ())
        ]
        health_summary = "; ".join(
            (
                f"{item.get('task_id')}: health={item.get('health_status') or '-'} "
                f"container={item.get('container_status') or '-'} "
                f"exit={item.get('exit_code')!r}"
            )
            for item in task_diagnostics
        )
        technical = (
            f"Swarm service {name!r} did not reach a healthy/running task within {timeout:.0f}s. "
            f"expected_image={expected_image!r}; "
            f"service_image={latest.service_image if latest else None!r}; "
            f"update_state={latest.update_state if latest else None!r}; "
            f"update_message={latest.update_message if latest else None!r}; "
            f"tasks={concise_tasks or 'none'}; "
            f"health={health_summary or 'none'}; "
            f"task_diagnostics={task_diagnostics!r}; "
            f"service_logs={service_logs[-12000:]}"
        )
        raise DeploymentError(
            technical,
            stage="swarm_startup",
            code="SWARM_START_TIMEOUT",
            recoverable=True,
            details={
                "expected_image": expected_image,
                "service_image": latest.service_image if latest else None,
                "update_state": latest.update_state if latest else None,
                "update_message": latest.update_message if latest else None,
                "replicas_desired": latest.replicas_desired if latest else None,
                "replicas_running": latest.replicas_running if latest else None,
                "healthcheck_configured": latest.healthcheck_configured if latest else False,
                "tasks": task_summary,
                "task_container_diagnostics": task_diagnostics,
                "service_logs": service_logs[-12000:],
            },
        )
