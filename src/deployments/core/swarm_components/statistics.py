"""Container resource statistics for Swarm services."""
from __future__ import annotations

import time
from typing import Any, Callable



def _container_stats_sample(container) -> dict[str, Any]:
    """Read one non-streaming Docker stats sample."""
    try:
        return container.stats(stream=False) or {}
    except TypeError:
        return container.stats() or {}



def _cpu_percent(
    first: dict[str, Any],
    second: dict[str, Any],
    *,
    cpu_limit_cores: float | None = None,
) -> float | None:
    first_cpu = (first.get("cpu_stats") or {})
    second_cpu = (second.get("cpu_stats") or {})
    first_total = float((first_cpu.get("cpu_usage") or {}).get("total_usage") or 0)
    second_total = float((second_cpu.get("cpu_usage") or {}).get("total_usage") or 0)
    first_system = float(first_cpu.get("system_cpu_usage") or 0)
    second_system = float(second_cpu.get("system_cpu_usage") or 0)
    cpu_delta = second_total - first_total
    system_delta = second_system - first_system
    if cpu_delta < 0 or system_delta <= 0:
        return None
    online = float(second_cpu.get("online_cpus") or 0)
    if online <= 0:
        online = float(
            len(((second_cpu.get("cpu_usage") or {}).get("percpu_usage") or []))
            or 1
        )
    used_cores = (cpu_delta / system_delta) * online
    if cpu_limit_cores is not None and cpu_limit_cores > 0:
        return round((used_cores / cpu_limit_cores) * 100.0, 2)
    return round((used_cores / online) * 100.0, 2)


def _memory_percent(
    sample: dict[str, Any],
    *,
    memory_limit_bytes: float | None = None,
) -> float | None:
    memory = sample.get("memory_stats") or {}
    used = float(memory.get("usage") or 0)
    limit = float(memory_limit_bytes or memory.get("limit") or 0)
    if used < 0 or limit <= 0:
        return None
    # cgroup v2 can expose cache separately; usage is still the
    # container's accounted memory and is the stable user-facing metric.
    return round((used / limit) * 100.0, 2)


def service_stats(name: str, *, inspect_service: Callable, primary_task_container: Callable, container_stats_sample: Callable, cpu_percent: Callable, memory_percent: Callable) -> dict[str, Any]:
    state = inspect_service(name)
    result: dict[str, Any] = {
        "exists": state is not None,
        "running": bool(
            state
            and state.replicas_desired > 0
            and state.replicas_running == state.replicas_desired
        ),
        "replicas_desired": state.replicas_desired if state else 0,
        "replicas_running": state.replicas_running if state else 0,
        "tasks": [task.__dict__ for task in (state.tasks if state else ())],
        "cpu": None,
        "memory": None,
        "metrics_available": False,
        "metrics_reason": None,
    }
    if state is None:
        result["metrics_reason"] = "service_not_found"
        return result

    container = None
    try:
        container = primary_task_container(name)
    except Exception as exc:
        result["metrics_reason"] = f"container_lookup_failed: {exc}"
    if container is None:
        if not result["metrics_reason"]:
            result["metrics_reason"] = "task_container_not_available_on_this_docker_node"
        return result

    try:
        # One sample often has zero CPU delta. Two samples make CPU
        # measurement deterministic for short-lived API requests.
        first = container_stats_sample(container)
        time.sleep(0.25)
        second = container_stats_sample(container)
        container_attrs = getattr(container, "attrs", {}) or {}
        if not isinstance(container_attrs, dict):
            container_attrs = {}
        host_config = container_attrs.get("HostConfig", {}) or {}
        if not isinstance(host_config, dict):
            host_config = {}
        cpu_limit_cores = None
        try:
            nano_cpus = float(host_config.get("NanoCpus") or 0)
            if nano_cpus > 0:
                cpu_limit_cores = nano_cpus / 1_000_000_000.0
            else:
                cpu_quota = float(host_config.get("CpuQuota") or 0)
                cpu_period = float(host_config.get("CpuPeriod") or 0)
                if cpu_quota > 0 and cpu_period > 0:
                    cpu_limit_cores = cpu_quota / cpu_period
        except (TypeError, ValueError):
            cpu_limit_cores = None
        memory_limit_bytes = None
        try:
            configured_memory = float(host_config.get("Memory") or 0)
            if configured_memory > 0:
                memory_limit_bytes = configured_memory
        except (TypeError, ValueError):
            memory_limit_bytes = None
        result["cpu"] = cpu_percent(
            first, second, cpu_limit_cores=cpu_limit_cores
        )
        result["memory"] = memory_percent(
            second, memory_limit_bytes=memory_limit_bytes
        )
        cpu_used_cores = None
        try:
            first_cpu = first.get("cpu_stats") or {}
            second_cpu = second.get("cpu_stats") or {}
            first_usage = first_cpu.get("cpu_usage") or {}
            second_usage = second_cpu.get("cpu_usage") or {}
            cpu_delta = float(second_usage.get("total_usage") or 0) - float(first_usage.get("total_usage") or 0)
            system_delta = float(second_cpu.get("system_cpu_usage") or 0) - float(first_cpu.get("system_cpu_usage") or 0)
            online = float(second_cpu.get("online_cpus") or len(second_usage.get("percpu_usage") or []) or 1)
            if cpu_delta > 0 and system_delta > 0:
                cpu_used_cores = round((cpu_delta / system_delta) * online, 4)
        except (TypeError, ValueError):
            cpu_used_cores = None
        memory_stats = second.get("memory_stats") or {}
        memory_usage = float(memory_stats.get("usage") or 0)
        result["cpu_cores"] = cpu_used_cores
        result["cpu_limit_cores"] = round(cpu_limit_cores, 4) if cpu_limit_cores is not None else None
        result["memory_usage"] = memory_usage if memory_usage > 0 else None
        result["memory_limit"] = memory_limit_bytes
        result["metrics_available"] = (
            result["cpu"] is not None or result["memory"] is not None
        )
        if not result["metrics_available"]:
            result["metrics_reason"] = "docker_stats_returned_no_usable_counters"
    except Exception as exc:
        result["metrics_reason"] = f"docker_stats_failed: {exc}"
    return result
