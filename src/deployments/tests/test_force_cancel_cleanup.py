import pytest


@pytest.mark.django_db
def test_force_cancel_cleanup_is_swarm_only_and_uses_owned_resource_journal(monkeypatch):
    from types import SimpleNamespace
    from services.api import runtime
    from deploy.models import DeploymentResource

    class FakeSwarmRuntime:
        def __init__(self):
            self.client = SimpleNamespace(services=SimpleNamespace())

    monkeypatch.setattr(runtime, "SwarmRuntime", FakeSwarmRuntime)
    monkeypatch.setattr(
        DeploymentResource.objects,
        "filter",
        lambda **kwargs: DeploymentResource.objects.none(),
    )
    service = SimpleNamespace(pk="service-123", active_revision_id=None)
    deploy = SimpleNamespace(pk=42)

    report = runtime._force_cancel_runtime_cleanup(
        service,
        container_name="svc",
        deploy=deploy,
    )

    assert report["runtime"] == "docker-swarm"
    assert report["services"] == []
    assert report["errors"] == []


def test_force_cancel_cleanup_stops_before_runtime_access_after_lifecycle_loss(monkeypatch):
    from types import SimpleNamespace
    from deployments.common.exceptions import StaleDeploymentWorkerError
    from services.api import runtime

    service = SimpleNamespace(pk="service-1", active_revision_id=None)
    deploy = SimpleNamespace(pk=42)
    monkeypatch.setattr(
        runtime,
        "SwarmRuntime",
        lambda: pytest.fail("stale cleanup must not connect to the Swarm manager"),
    )

    with pytest.raises(StaleDeploymentWorkerError):
        runtime._force_cancel_runtime_cleanup(
            service,
            container_name="svc",
            deploy=deploy,
            ownership_check=lambda: False,
        )
