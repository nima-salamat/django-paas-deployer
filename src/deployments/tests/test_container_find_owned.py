from deployments.core.manager import container_manager
from deployments.core.manager.container_manager import Container


def test_find_owned_lists_by_positive_owner_labels_without_fake_container_name(monkeypatch):
    expected = [{"name": "tenant-app", "labels": {"service.id": "service-1"}}]

    class FakeContainers:
        def list(self, *, all, filters):
            assert all is True
            assert filters == {
                "label": [
                    "managed-by=django-paas-deployer",
                    "deployment.id=deploy-1",
                    "service.id=service-1",
                ]
            }
            return expected

    class FakeDockerClient:
        containers = FakeContainers()

    class FakeClient:
        client = FakeDockerClient()

    monkeypatch.setattr(container_manager, "Client", lambda: FakeClient())

    assert Container.find_owned(service_id="service-1", deployment_id="deploy-1") == expected
