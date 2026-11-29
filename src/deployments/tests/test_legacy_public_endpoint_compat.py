from types import SimpleNamespace

from django.test import override_settings

from deployments.celery.services.deploy_service import _ensure_legacy_app_public_endpoint
from deployments.core.swarm import _service_labels
from deployments.core.types import EndpointSpec
from core.global_settings.config import default_ports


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


@override_settings(DEPLOYMENT_DOMAIN="deploy.echonode.website")
def test_legacy_default_endpoint_generates_traefik_swarm_service_labels():
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=True),),
    )
    endpoints = _ensure_legacy_app_public_endpoint(
        [],
        runtime_graph=graph,
        plan_type="APP",
        port=8000,
    )
    config = SimpleNamespace(
        name="app-9dba8749-something2",
        labels={
            "service.id": "9dba8749-13db-4f10-8a6d-2f455b2d8823",
            "deployment.id": "40e3c451-8c6f-44fd-9ae4-3076ca145628",
            "process.name": "web",
        },
        endpoints=endpoints,
        public_host=None,
    )

    labels = _service_labels(config)

    assert labels["traefik.enable"] == "true"
    assert labels["traefik.swarm.network"] == "proxy_net"
    assert (
        labels["traefik.http.routers.app-9dba8749-something2-http.rule"]
        == "Host(`app-9dba8749-something2.deploy.echonode.website`)"
    )
    assert (
        labels["traefik.http.services.app-9dba8749-something2-http.loadbalancer.server.port"]
        == "8000"
    )


@override_settings(DEPLOYMENT_DOMAIN="deploy.echonode.website")
def test_fastapi_flask_and_php_legacy_routes_use_their_actual_listening_ports():
    # These match the platform launch contracts:
    # FastAPI/Uvicorn=8000, Flask/Gunicorn=8000, PHP/Apache=80.
    expected_ports = {
        "fastapi": 8000,
        "flask": 8000,
        "php": 80,
        "laravel": 80,
    }
    graph = SimpleNamespace(
        processes=(SimpleNamespace(name="web", enabled=True),),
    )

    for platform, expected_port in expected_ports.items():
        assert default_ports[platform] == expected_port

        endpoints = _ensure_legacy_app_public_endpoint(
            [],
            runtime_graph=graph,
            plan_type="APP",
            port=default_ports[platform],
        )
        config = SimpleNamespace(
            name=f"app-{platform}",
            labels={
                "service.id": f"service-{platform}",
                "deployment.id": f"deployment-{platform}",
                "process.name": "web",
            },
            endpoints=endpoints,
            public_host=None,
        )

        labels = _service_labels(config)
        router = f"app-{platform}-http"

        assert labels["traefik.enable"] == "true"
        assert labels["traefik.swarm.network"] == "proxy_net"
        assert (
            labels[f"traefik.http.routers.{router}.rule"]
            == f"Host(`app-{platform}.deploy.echonode.website`)"
        )
        assert (
            labels[f"traefik.http.services.{router}.loadbalancer.server.port"]
            == str(expected_port)
        )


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
