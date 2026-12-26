from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _source(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_deploy_api_uses_rebuild_teardown_composition_boundary():
    api = _source("..", "deploy", "apis.py")
    assert "create_rebuild_runtime_teardown(" in api
    assert "from deployments.core.swarm import" not in api
    assert "from deployments.core.manager.image_manager import" not in api
    assert "from deployments.core.db_deployer import (" in api
    assert "DBDeployer" not in api
    assert "RebuildRuntimeTeardown(" not in api


def test_rebuild_teardown_factory_owns_concrete_runtime_bindings():
    factory = _source("infrastructure", "rebuild_teardown.py")
    assert "from deployments.core.swarm import SwarmRuntime" in factory
    assert "from deployments.core.db_deployer import DBDeployer" in factory
    assert "Image.remove_by_name" in factory
    assert "RebuildRuntimeTeardown(" in factory
