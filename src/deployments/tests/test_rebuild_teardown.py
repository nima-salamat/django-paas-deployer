from unittest.mock import Mock

from deployments.application.rebuild_teardown import RebuildRuntimeTeardown


def test_database_rebuild_teardown_retries_without_using_application_fallback():
    error = RuntimeError("owner label mismatch")
    database_deployer = Mock()
    database_deployer.remove.side_effect = [error, error]
    runtime_factory = Mock()
    remove_image = Mock()
    service = Mock(pk="service-1")
    teardown = RebuildRuntimeTeardown(
        database_deployer_factory=lambda: database_deployer,
        runtime_factory=runtime_factory,
        remove_image=remove_image,
        canonical_image_ref=lambda name, tag: f"{name}:{tag}",
        logger=Mock(),
    )

    result = teardown.execute(
        service=service,
        container_name="db-service-1",
        is_database=True,
    )

    assert result is error
    assert database_deployer.remove.call_count == 2
    runtime_factory.assert_not_called()
    remove_image.assert_not_called()
