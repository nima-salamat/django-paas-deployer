"""Failure evidence collection and classification for Docker Swarm workloads."""
from __future__ import annotations

import logging
import re
from typing import Any, Mapping, TYPE_CHECKING

import docker

from deployments.common.exceptions import DeploymentError, FailureCertainty
from deployments.core.swarm_compiler import _validate_service_name
from deployments.runtime.execution_contract import (
    RuntimeExecutionContract,
    validate_swarm_contract,
)

if TYPE_CHECKING:
    from deployments.core.swarm import SwarmTaskState

logger = logging.getLogger(__name__)



class SwarmDiagnostics:
    """Collect Docker and persisted log evidence and classify startup failures."""


    def __init__(self, client):
        self.client = client


    def _service_logs_for_failure(self, name: str, *, tail: int = 200) -> str:
        """Best-effort failure logs from Docker or the persistent Fluent Bit store."""
        service = None
        labels = {}
        try:
            service = self.client.services.get(_validate_service_name(name))
            attrs = service.attrs or {}
            spec = attrs.get("Spec") or {}
            labels = dict(spec.get("Labels") or {})
            task_template = spec.get("TaskTemplate") or {}
            log_driver = dict(task_template.get("LogDriver") or {})
            if str(log_driver.get("Name") or "").lower() != "fluentd":
                raw_logs = service.logs(
                    stdout=True,
                    stderr=True,
                    timestamps=True,
                    tail=tail,
                )
                if isinstance(raw_logs, bytes):
                    return raw_logs.decode("utf-8", errors="replace")
                if raw_logs:
                    return "".join(
                        chunk.decode("utf-8", errors="replace")
                        if isinstance(chunk, bytes)
                        else str(chunk)
                        for chunk in raw_logs
                    )
        except Exception as exc:
            logger.debug(
                "Native Swarm service log retrieval unavailable for %s: %s",
                name,
                exc,
            )

        # Docker's Service.logs API only supports json-file/journald. With the
        # Fluentd driver, the durable log database is the canonical source.
        service_id = str(labels.get("passdeployer.service") or "").strip()
        if not service_id:
            return ""
        try:
            from django.conf import settings
            from logs.models import ServiceLogEntry

            alias = getattr(settings, "DEPLOYMENT_LOG_DB_ALIAS", None) or "default"
            query = ServiceLogEntry.objects.using(alias).filter(service_id=service_id)
            deployment_id = str(labels.get("passdeployer.deployment") or "").strip()
            if deployment_id:
                query = query.filter(deploy_id=deployment_id)
            rows = list(
                query.order_by("-ts", "-id")
                .values("ts", "stream", "message")[: max(1, min(int(tail), 1000))]
            )
            rows.reverse()
            return "".join(
                f"{row['ts'].isoformat() if row.get('ts') else ''} "
                f"[{row.get('stream') or 'stdout'}] {row.get('message') or ''}\n"
                for row in rows
            )
        except Exception as exc:
            logger.debug(
                "Persistent log lookup failed for Swarm service %s: %s",
                name,
                exc,
            )
            return ""

    def _task_logs_for_failure(self, task: SwarmTaskState, *, tail: int = 200) -> str:
        """Read exact task logs from Docker or the Fluent Bit PostgreSQL store."""
        if not task.container_id:
            return ""
        container = None
        labels = {}
        driver = ""
        try:
            container = self.client.containers.get(task.container_id)
            attrs = container.attrs or {}
            config = attrs.get("Config") or {}
            labels = dict(config.get("Labels") or {})
            host_config = attrs.get("HostConfig") or {}
            log_config = host_config.get("LogConfig") or {}
            driver = str(log_config.get("Type") or "").lower()
            if driver != "fluentd":
                raw_logs = container.logs(
                    stdout=True,
                    stderr=True,
                    timestamps=True,
                    tail=tail,
                )
                if isinstance(raw_logs, bytes):
                    return raw_logs.decode("utf-8", errors="replace")
                if not raw_logs:
                    return ""
                return "".join(
                    chunk.decode("utf-8", errors="replace")
                    if isinstance(chunk, bytes)
                    else str(chunk)
                    for chunk in raw_logs
                )
        except Exception as exc:
            logger.debug(
                "Native task log retrieval unavailable for task=%s container=%s: %s",
                task.task_id,
                task.container_id,
                exc,
            )
            # We still try the persistent store below. The task container may
            # have exited and the Docker SDK may no longer expose its config.

        service_id = str(
            labels.get("passdeployer.service")
            or labels.get("service.id")
            or labels.get("io.passdeployer.service")
            or ""
        ).strip()
        deployment_id = str(
            labels.get("passdeployer.deployment")
            or labels.get("deployment.id")
            or labels.get("io.passdeployer.deployment")
            or ""
        ).strip()
        try:
            from django.conf import settings
            from logs.models import ServiceLogEntry, ServiceLogStream

            alias = getattr(settings, "DEPLOYMENT_LOG_DB_ALIAS", None) or "default"
            stream_query = ServiceLogStream.objects.using(alias).filter(
                container_id=task.container_id
            )
            if service_id:
                stream_query = stream_query.filter(service_id=service_id)
            if deployment_id:
                stream_query = stream_query.filter(deploy_id=deployment_id)
            stream_ids = stream_query.values_list("id", flat=True)
            query = ServiceLogEntry.objects.using(alias).filter(
                stream_id__in=stream_ids,
            )
            if service_id:
                query = query.filter(service_id=service_id)
            if deployment_id:
                query = query.filter(deploy_id=deployment_id)
            rows = list(
                query.order_by("-ts", "-id")
                .values("ts", "stream", "message")[: max(1, min(int(tail), 1000))]
            )
            rows.reverse()
            return "".join(
                f"{row['ts'].isoformat() if row.get('ts') else ''} "
                f"[{row.get('stream') or 'stdout'}] {row.get('message') or ''}\\n"
                for row in rows
            )
        except Exception as exc:
            logger.debug(
                "Persistent task log lookup failed task=%s container=%s: %s",
                task.task_id,
                task.container_id,
                exc,
            )
            return ""

    def _task_container_diagnostics(self, task: SwarmTaskState) -> dict[str, Any]:
        """Collect safe local container state for a Swarm readiness failure."""
        result: dict[str, Any] = {
            "task_id": task.task_id,
            "container_id": task.container_id,
            "health_status": task.health_status,
            "exit_code": getattr(task, "exit_code", None),
            "oom_killed": None,
            "memory_limit_bytes": getattr(task, "memory_limit_bytes", None),
            "nano_cpus": getattr(task, "nano_cpus", None),
        }
        if not task.container_id:
            return result
        try:
            container = self.client.containers.get(task.container_id)
            container.reload()
            attrs = container.attrs or {}
            state = attrs.get("State") or {}
            config = attrs.get("Config") or {}
            host_config = attrs.get("HostConfig") or {}
            health = state.get("Health") or {}
            health_log = health.get("Log") or []
            recent_health = []
            for item in health_log[-5:]:
                recent_health.append(
                    {
                        "start": item.get("Start"),
                        "end": item.get("End"),
                        "exit_code": item.get("ExitCode"),
                        "output": str(item.get("Output") or "")[-2000:],
                    }
                )
            result.update(
                {
                    "container_status": str(attrs.get("State", {}).get("Status") or ""),
                    "health_status": (
                        str(health.get("Status") or task.health_status or "").strip().lower()
                        or None
                    ),
                    "health_failing_streak": health.get("FailingStreak"),
                    "running": state.get("Running"),
                    "restarting": state.get("Restarting"),
                    "exit_code": (
                        state.get("ExitCode")
                        if state.get("ExitCode") is not None
                        else task.exit_code
                    ),
                    "oom_killed": state.get("OOMKilled"),
                    "memory_limit_bytes": (
                        int(host_config.get("Memory") or 0)
                        or getattr(task, "memory_limit_bytes", None)
                    ),
                    "memory_swap_limit_bytes": int(host_config.get("MemorySwap") or 0) or None,
                    "nano_cpus": int(host_config.get("NanoCpus") or 0) or getattr(task, "nano_cpus", None),
                    "container_image": str(config.get("Image") or ""),
                    "error": str(state.get("Error") or ""),
                    "started_at": str(state.get("StartedAt") or ""),
                    "finished_at": str(state.get("FinishedAt") or ""),
                    "path": str(attrs.get("Path") or ""),
                    "args": list(attrs.get("Args") or []),
                    "entrypoint": list(config.get("Entrypoint") or []),
                    "cmd": list(config.get("Cmd") or []),
                    "health_log": recent_health,
                }
            )
        except Exception as exc:
            result["inspection_error"] = f"{type(exc).__name__}: {exc}"
        return result

    def _service_container_spec(self, name: str) -> dict[str, Any]:
        """Return the observed Swarm ContainerSpec using Docker-native fields."""
        service = self.client.services.get(_validate_service_name(name))
        attrs = getattr(service, "attrs", {}) or {}
        return dict(
            ((attrs.get("Spec") or {}).get("TaskTemplate") or {}).get("ContainerSpec")
            or {}
        )

    def _runtime_contract_failure(
        self,
        name: str,
        *,
        contract: RuntimeExecutionContract | None,
        expected_image: str | None,
        provenance: Mapping[str, Any] | None = None,
    ) -> DeploymentError | None:
        if contract is None:
            return None
        try:
            observed = self._service_container_spec(name)
        except Exception:
            return None
        validation = validate_swarm_contract(
            contract,
            service_doc={
                "entrypoint": None,
                "command": observed.get("Command"),
                "args": observed.get("Args"),
            },
            boundary="swarm_container_spec_observed",
        )
        if validation["valid"]:
            return None
        safe_provenance = dict(provenance or {})
        return DeploymentError(
            "The observed Swarm ContainerSpec does not match the canonical runtime execution contract.",
            stage="swarm_startup",
            code="RUNTIME_ENTRYPOINT_CONTRACT_VIOLATION",
            user_message=(
                "Deployment startup failed because the runtime execution contract "
                "changed before the application process was started."
            ),
            technical_message=(
                "Observed Swarm ContainerSpec differs from the expected runtime contract: "
                f"expected={validation['expected']!r}; actual={validation['actual']!r}; "
                f"service={name!r}"
            ),
            certainty="OBSERVED",
            details={
                **validation,
                **safe_provenance,
                "service": name,
                "expected_image": expected_image,
                "observed_container_spec": observed,
                "first_detected_boundary": "swarm_container_spec",
            },
        )

    def _startup_process_failure(
        self,
        *,
        service_name: str,
        task_id: str,
        exit_code: int | None,
        task_diagnostics: Mapping[str, Any],
        service_logs: str,
        expected_image: str | None,
        task_error: str = "",
        task_message: str = "",
        task_logs: str = "",
        provenance: Mapping[str, Any] | None = None,
    ) -> DeploymentError | None:
        """Classify process-level startup failures from exact task evidence.

        Service logs can include output from old/replaced Swarm tasks. Prefer logs
        collected directly from this task's container whenever available.
        """
        evidence_logs = task_logs if str(task_logs or "").strip() else service_logs
        evidence_source = "task_container" if str(task_logs or "").strip() else "service_fallback"
        combined = " ".join(
            value for value in (
                str(task_error or ""),
                str(task_message or ""),
                str(task_diagnostics.get("error") or ""),
                str(task_diagnostics.get("path") or ""),
                str(task_diagnostics.get("args") or ""),
                str(evidence_logs[-4000:] or ""),
            )
            if value
        ).lower()

        def _safe_diagnostic(value: Any, *, limit: int = 600) -> str:
            text = str(value or "").replace("\n", " ").replace("\r", " ")
            text = re.sub(
                r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b"
                r"(\s*[:=]\s*|\s+)[^\s,;]+",
                r"\1=[REDACTED]",
                text,
            )
            return text[:limit]

        def _safe_log_excerpt(value: Any, *, limit: int = 12000) -> str:
            text = str(value or "")
            text = re.sub(
                r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b"
                r"(\s*[:=]\s*|\s+)[^\s,;]+",
                r"\1=[REDACTED]",
                text,
            )
            return text[-limit:]

        matching_log_lines = [
            _safe_diagnostic(line, limit=500)
            for line in (evidence_logs or "").splitlines()
            if re.search(
                r"not found|no such file|exec:|error|fatal|permission denied|"
                r"command not found|cannot execute|failed to start|oom|out of memory|"
                r"killed process|signal 9",
                line,
                flags=re.IGNORECASE,
            )
        ][-8:]
        details = {
            **dict(provenance or {}),
            "boundary": "swarm_task_container",
            "service": service_name,
            "task_id": task_id,
            "exit_code": exit_code,
            "expected_image": expected_image,
            "task_error": _safe_diagnostic(task_error),
            "task_message": _safe_diagnostic(task_message),
            "task_diagnostics": dict(task_diagnostics),
            "task_logs": _safe_log_excerpt(task_logs),
            "service_logs": _safe_log_excerpt(service_logs),
            "log_evidence_source": evidence_source,
            "matching_task_log_lines": matching_log_lines,
            # Keep the old key for clients that already display it.
            "matching_service_log_lines": matching_log_lines,
        }
        if "exec format error" in combined:
            technical = (
                f"Swarm task {task_id!r} failed with an executable format error. "
                f"The observed command could not be executed by the container runtime."
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code="RUNTIME_ARTIFACT_INTERPRETER_INVALID",
                user_message=(
                    "The runtime executable is incompatible with the built application artifact."
                ),
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={**details, "failure_reason": "exec_format_error"},
            )
        if exit_code == 126 and "permission denied" in combined:
            technical = (
                f"Swarm task {task_id!r} failed with permission denied while starting "
                f"the application executable."
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code="RUNTIME_ARTIFACT_EXECUTION_PERMISSION_DENIED",
                user_message=(
                    "The runtime executable in the application artifact is not executable."
                ),
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={**details, "failure_reason": "permission_denied"},
            )
        if exit_code == 127 and "not found" in combined:
            first_command = (
                (task_diagnostics.get("args") or [""])[0]
                if isinstance(task_diagnostics.get("args"), (list, tuple))
                else task_diagnostics.get("args")
            )
            first_entrypoint = (
                (task_diagnostics.get("entrypoint") or [""])[0]
                if isinstance(task_diagnostics.get("entrypoint"), (list, tuple))
                else task_diagnostics.get("entrypoint")
            )
            first_cmd = (
                (task_diagnostics.get("cmd") or [""])[0]
                if isinstance(task_diagnostics.get("cmd"), (list, tuple))
                else task_diagnostics.get("cmd")
            )
            technical = (
                f"Swarm task {task_id!r} exited with code 127 and reported 'not found'. "
                f"task_error={_safe_diagnostic(task_error)!r}; "
                f"task_message={_safe_diagnostic(task_message)!r}; "
                f"container_error={_safe_diagnostic(task_diagnostics.get('error'))!r}; "
                f"container_path={_safe_diagnostic(task_diagnostics.get('path'))!r}; "
                f"entrypoint_executable={_safe_diagnostic(first_entrypoint)!r}; "
                f"container_args_executable={_safe_diagnostic(first_command)!r}; "
                f"image_cmd_executable={_safe_diagnostic(first_cmd)!r}; "
                f"matching_task_log_lines={matching_log_lines!r}"
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code="SWARM_APPLICATION_PROCESS_EXITED",
                user_message=(
                    "The application process exited during startup. "
                    "Review deployment diagnostics for the exact executable error."
                ),
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={**details, "failure_reason": "exit_127_not_found"},
            )
        if exit_code == 137:
            oom_killed = task_diagnostics.get("oom_killed")
            memory_limit_bytes = task_diagnostics.get("memory_limit_bytes")
            memory_limit_mb = (
                round(int(memory_limit_bytes) / (1024 * 1024), 1)
                if memory_limit_bytes not in (None, "", 0, "0")
                else None
            )
            confirmed_oom = oom_killed is True
            if confirmed_oom:
                code = "SWARM_TASK_OOM_KILLED"
                reason = "exit_137_oom_confirmed"
                user_message = (
                    "Docker confirmed that the application container was OOM-killed. "
                    "Check its memory limit and the node's available memory."
                )
                cause = "Docker confirmed OOMKilled=true."
            else:
                code = "SWARM_TASK_EXIT_137"
                reason = "exit_137_oom_unconfirmed"
                user_message = (
                    "The application container exited with status 137. This is commonly "
                    "associated with SIGKILL, but Docker did not confirm an OOM kill. "
                    "Check the node and Docker daemon logs for the exact cause."
                )
                cause = (
                    "Exit status 137 is commonly associated with SIGKILL (128 + 9), "
                    "but the exit status alone does not prove the signal or an OOM event."
                )
            technical = (
                f"Swarm task {task_id!r} exited with status 137. {cause} "
                f"oom_killed={oom_killed!r}; memory_limit_bytes={memory_limit_bytes!r}; "
                f"memory_limit_mb={memory_limit_mb!r}; "
                f"container_error={_safe_diagnostic(task_diagnostics.get('error'))!r}; "
                f"inspection_error={_safe_diagnostic(task_diagnostics.get('inspection_error'))!r}; "
                f"task_error={_safe_diagnostic(task_error)!r}; "
                f"task_message={_safe_diagnostic(task_message)!r}; "
                f"log_evidence_source={evidence_source!r}; "
                f"matching_task_log_lines={matching_log_lines!r}"
            )
            return DeploymentError(
                technical,
                stage="swarm_startup",
                code=code,
                user_message=user_message,
                technical_message=technical,
                certainty=FailureCertainty.OBSERVED,
                details={
                    **details,
                    "failure_reason": reason,
                    "exit_status_interpretation": (
                        "commonly SIGKILL (128 + 9), but not conclusive"
                    ),
                    "oom_confirmed": confirmed_oom,
                    "oom_status": (
                        "confirmed" if confirmed_oom
                        else "not_confirmed" if oom_killed is False
                        else "unknown"
                    ),
                    "memory_limit_bytes": memory_limit_bytes,
                    "memory_limit_mb": memory_limit_mb,
                },
            )
        return None
