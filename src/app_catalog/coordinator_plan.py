"""Load and validate an immutable Ready App execution graph."""

from __future__ import annotations

from .models import ApplicationInstance
from .plan import ApplicationPlan, ServicePlan


def load_application_execution_plan(instance_id: str) -> tuple[ApplicationInstance, ApplicationPlan]:
    """Load only the immutable coordinator graph persisted at installation time."""
    instance = ApplicationInstance.objects.prefetch_related("services__deploy").get(pk=instance_id)
    snapshot = dict(instance.definition_snapshot or {})
    graph = dict(snapshot.get("_application_orchestration") or {})
    specs = list(graph.get("services") or [])
    if not specs:
        raise ValueError("Application installation is missing its immutable orchestration graph.")
    service_plans = [
        ServicePlan(
            key=str(spec["key"]),
            role=str(spec.get("role") or "app"),
            platform=str(spec.get("platform") or "docker"),
            plan_type=str(spec.get("plan_type") or "APP"),
            dependencies=tuple(str(dep) for dep in (spec.get("depends_on") or ())),
            required=bool(spec.get("required", True)),
            replicas=int(spec.get("replicas") or 1),
        )
        for spec in specs
    ]
    plan = ApplicationPlan(
        id=str(instance.catalog_id),
        version=str(instance.definition_version),
        variant=str(instance.variant_id),
        services=tuple(service_plans),
    )
    plan.topological_order()
    plan.validate_dependency_semantics()
    binding_keys = {str(key) for key in instance.services.values_list("service_key", flat=True)}
    graph_keys = {service.key for service in plan.services}
    if binding_keys != graph_keys:
        raise ValueError("Application service bindings do not match the immutable application graph.")
    return instance, plan
