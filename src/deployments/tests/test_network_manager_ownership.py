from types import SimpleNamespace

from deployments.core.manager.network_manager import Network


def test_network_create_keeps_managed_by_label_server_owned(monkeypatch):
    captured = {}

    class FakeNetworks:
        def create(self, **kwargs):
            captured.update(kwargs)
            return object()

    client = SimpleNamespace(networks=FakeNetworks())
    monkeypatch.setattr(
        "deployments.core.manager.client_manager.get_docker_client",
        lambda *args, **kwargs: client,
    )

    Network(
        "net-framework-e2e",
        labels={
            "managed-by": "untrusted-caller",
            "passdeployer.test_run": "framework-run-123",
        },
    ).create()

    assert captured["labels"] == {
        "managed-by": "django-paas-deployer",
        "passdeployer.test_run": "framework-run-123",
    }
