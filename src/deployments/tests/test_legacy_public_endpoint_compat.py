from types import SimpleNamespace

from deployments.celery.services.deploy_service import _ensure_legacy_app_public_endpoint
from deployments.core.types import EndpointSpec


def test_legacy_app_without_endpoint_snapshot_gets_public_http_route():
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=True),),
    )

    endpoints = _ensure_legacy_app_public_endpoint(
        [],
        runtime_graph=graph,
        plan_type="APP",
        port=8000,
    )

    assert len(endpoints) == 1
    endpoint = endpoints[0]
    assert isinstance(endpoint, EndpointSpec)
    assert endpoint.name == "http"
    assert endpoint.target_port == 8000
    assert endpoint.protocol == "http"
    assert endpoint.exposure == "public"
    assert endpoint.hostname == ""
    assert endpoint.process == "web"
    assert endpoint.enabled is True


def test_legacy_app_with_no_process_snapshot_uses_default_web_process():
    graph = SimpleNamespace(processes=())

    endpoints = _ensure_legacy_app_public_endpoint(
        [],
        runtime_graph=graph,
        plan_type="APP",
        port=8000,
    )

    assert len(endpoints) == 1
    assert endpoints[0].process == "web"
    assert endpoints[0].exposure == "public"


def test_legacy_app_does_not_override_explicit_internal_endpoint():
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=True),),
    )
    internal = EndpointSpec(
        name="internal-api",
        target_port=8000,
        protocol="http",
        exposure="internal",
    )

    endpoints = _ensure_legacy_app_public_endpoint(
        [internal],
        runtime_graph=graph,
        plan_type="APP",
        port=8000,
    )

    assert endpoints == [internal]


def test_legacy_database_without_endpoint_snapshot_stays_private():
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=True),),
    )

    endpoints = _ensure_legacy_app_public_endpoint(
        [],
        runtime_graph=graph,
        plan_type="DATABASE",
        port=8000,
    )

    assert endpoints == []


def test_legacy_app_without_enabled_web_process_stays_private():
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=False),),
    )

    endpoints = _ensure_legacy_app_public_endpoint(
        [],
        runtime_graph=graph,
        plan_type="APP",
        port=8000,
    )

    assert endpoints == []


def test_legacy_app_with_invalid_port_does_not_get_public_route():
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=True),),
    )

    endpoints = _ensure_legacy_app_public_endpoint(
        [],
        runtime_graph=graph,
        plan_type="APP",
        port=70000,
    )

    assert endpoints == []
