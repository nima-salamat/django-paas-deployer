from pathlib import Path
import ast


ROOT = Path(__file__).resolve().parents[1]


def _source(*parts: str) -> str:
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


def _tree(*parts: str) -> ast.Module:
    return ast.parse(_source(*parts))


def _deploy_models_source() -> str:
    """Concatenate the ``deploy.models`` package modules.

    The deploy models were split from a single module into a package grouped by
    responsibility. Source-inspection contracts read the whole package so they
    stay layout-independent.
    """
    package = ROOT.parent / "deploy" / "models"
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(package.glob("*.py"))
        if path.name != "__init__.py"
    )


def test_swarm_adapter_has_native_plan_boundary_without_legacy_config():
    source = _source("runtime", "swarm", "adapter.py")
    assert "DeploymentConfig" not in source
    assert "DeploymentPlanCompatibilityCompiler" not in source
    assert "deployment_config" not in source
    assert "def _plan_config(plan" in source


def test_native_deploy_service_uses_lifecycle_executor_for_swarm():
    facade = _source("celery", "services", "deploy_service.py")
    pipeline = _source("celery", "services", "deployment_pipeline.py")
    source_stage = _source("celery", "services", "pipeline", "source_processing.py")
    swarm_stage = _source("celery", "services", "pipeline", "swarm_deployment.py")
    native_stage = _source("celery", "services", "pipeline", "native_lifecycle.py")
    assert "def _execute_native_swarm_lifecycle(" in facade
    assert "return self._deployment_pipeline()._execute_native_swarm_lifecycle(" in facade
    assert "DeploymentLifecycleExecutor(store).execute(" in native_stage
    assert "CallbackDeploymentStrategy(build_plan=build_plan)" in native_stage
    assert "DeployFacade" not in native_stage
    assert "swarm_enabled" not in native_stage
    assert "def _execute_swarm_deployment(" in facade
    assert "return execute_native_swarm_lifecycle(" in pipeline
    assert "pipeline._execute_native_swarm_lifecycle(" in swarm_stage
    assert "pipeline._execute_swarm_deployment(" in source_stage


def test_deploy_service_execution_methods_are_compatibility_facades():
    facade = _source("celery", "services", "deploy_service.py")
    pipeline = _source("celery", "services", "deployment_pipeline.py")
    assert "def _deployment_pipeline(self)" in facade
    for name in (
        "_process_deployment",
        "_execute_swarm_deployment",
        "_execute_native_swarm_lifecycle",
    ):
        assert f"return self._deployment_pipeline().{name}(" in facade
        assert f"def {name}(" in pipeline
    assert "class DeploymentVolumeResolver" in _source("celery", "services", "pipeline", "volumes.py")
    assert "DeploymentExecutionPipeline." not in _source("celery", "services", "pipeline", "volumes.py")


def test_native_build_resolves_base_images_without_shadowing_outer_config():
    source = _source("celery", "services", "pipeline", "native_lifecycle.py")
    assert "resolved_build_config = replace(" in source
    assert 'base_images=dict(resolved_bases or {})' in source
    assert "build_config.base_images =" not in source

    tree = ast.parse(source)
    native = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name == "execute_native_swarm_lifecycle"
    )
    build_plan = next(
        node
        for node in native.body
        if isinstance(node, ast.FunctionDef) and node.name == "build_plan"
    )
    assignments = [
        target
        for node in ast.walk(build_plan)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (
            node.targets if isinstance(node, ast.Assign) else [node.target]
        )
    ]
    assert not any(
        isinstance(target, ast.Name) and target.id == "build_config"
        for target in assignments
    )
    assert "config=resolved_build_config" in source


def test_native_plan_carries_artifact_and_release_identity():
    source = _source("planning", "plan.py")
    assert "artifact_digest: str" in source
    assert "release_id: str | None" in source
    assert "release_spec:" in source


def test_runtime_apply_and_rollback_are_cancellable():
    contract = _source("runtime", "contract.py")
    assert "def apply(self, plan: Any, *, operation_key: str, cancel_check:" in contract
    assert "cancel_check: Callable[[], bool] | None = None" in contract
    assert "def rollback(" in contract
    assert "cancel_check: Callable[[], bool] | None = None" in contract


def test_swarm_capability_matches_supported_replica_range():
    source = _source("runtime", "swarm", "adapter.py")
    assert '"replica_limit": "0..8"' in source
    swarm = _source("core", "swarm.py")
    assert "1 <= replicas <= 8" in swarm or "0 <= replicas <= 8" in swarm


def test_swarm_process_graph_application_is_owned_by_a_facade_collaborator():
    facade = _source("core", "swarm.py")
    collaborator = _source("core", "swarm_components", "processes.py")

    assert "return self.process_orchestrator.apply_processes(" in facade
    assert "class SwarmProcessOrchestrator" in collaborator
    assert "runtime._last_apply_recovery = recovery" in collaborator


def test_build_artifact_immutability_uses_django_adding_state_for_uuid_primary_keys():
    models = ast.parse(_source("..", "deploy", "models", "artifacts.py"))
    artifact = next(
        node for node in models.body
        if isinstance(node, ast.ClassDef) and node.name == "BuildArtifact"
    )
    save = next(
        node for node in artifact.body
        if isinstance(node, ast.FunctionDef) and node.name == "save"
    )
    source = ast.unparse(save)
    assert "self._state.adding" in source
    assert "if self.pk" not in source


def test_release_and_artifact_are_separate_from_cache_artifacts():
    models = _deploy_models_source()
    assert "class BuildArtifact(" in models
    assert "class Release(" in models
    assert "class BuildCacheArtifact(" in models
    assert 'release_reference = models.ForeignKey(' in models
    assert 'artifact = models.ForeignKey(' in models


def test_release_fingerprint_is_content_deterministic():
    models = ast.parse(_source("..", "deploy", "models", "release.py"))
    release = next(node for node in models.body if isinstance(node, ast.ClassDef) and node.name == "Release")
    fingerprint = next(
        node for node in release.body
        if isinstance(node, ast.FunctionDef) and node.name == "fingerprint"
    )
    assert any(isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "sha256" for node in ast.walk(fingerprint))


def test_new_migration_is_db_only_and_follows_current_deploy_head():
    migration = _source("..", "deploy", "migrations", "0032_release_and_build_artifact.py")
    assert '("deploy", "0031_align_model_indexes_and_base_fields")' in migration
    assert '("services", "0031_service_process_replicas")' in migration
    forbidden = ("Docker", "Celery", "Redis", "requests.", "urllib.")
    assert not any(token in migration for token in forbidden)


def test_runtime_spec_redacts_sensitive_environment_from_native_plan():
    source = _source("planning", "runtime_spec.py")
    assert "def from_plan(" in source
    assert "_is_sensitive_key(key)" in source
    assert '"[SECRET_REF]"' in source


def test_swarm_artifact_reference_is_portable_after_publish():
    source = _source("runtime", "artifacts.py")
    assert "SWARM_IMAGE_REGISTRY" in source
    assert 'image_ref.startswith(registry + "/")' in source
    deploy_source = _source("celery", "services", "pipeline", "native_lifecycle.py")
    assert "published_image_ref = str(published.image_ref)" in deploy_source


def test_release_promotion_retires_previous_release():
    source = _source("core", "state", "manager.py")
    assert 'status="retired"' in source
    assert 'retired_at=now' in source
    assert 'status="promoted"' in source


def test_deploy_service_uses_canonical_runtime_contract_imports():
    deploy = _source("celery", "services", "deploy_service.py")
    stop = _source("celery", "services", "stop_service.py")
    assert "deployments.runtime.runtime_spec" not in deploy
    assert "deployments.runtime.identity" not in deploy
    assert "deployments.runtime.identity" not in stop
    assert "from deployments.runtime.contract import RuntimeIdentity" in deploy
    assert "from deployments.runtime.contract import RuntimeIdentity" in stop
