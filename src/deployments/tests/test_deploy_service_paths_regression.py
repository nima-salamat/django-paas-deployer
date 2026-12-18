"""Regression coverage for DeployService's explicit config handoff."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _source(path):
    """Read repository source independently of pytest's working directory."""
    return (ROOT / path).read_text(encoding="utf-8")


def test_process_deployment_passes_resolved_config_to_swarm_boundary():
    """The production path must hand the same resolved config to the Swarm executor.

    This is deliberately source-level because the repository's Django/Celery
    runtime dependencies are not available in the lightweight test environment.
    The assertion targets the concrete regression: the Swarm boundary must not reach
    into a local variable named _paths_cfg created by another method.
    """
    source = _source("deployments/celery/services/deploy_service.py")

    assert "_paths_cfg" not in source
    assert 'cfg["resolved_paths"] = dict(paths_cfg)' in source
    assert "def _execute_swarm_deployment(" in source
    assert "*, cfg: dict," in source
    assert "state_tracker,\n                cfg=cfg," in source
    assert 'cfg.get("resolved_paths", {})' in source


def test_missing_path_configuration_has_a_safe_empty_mapping():
    """Missing paths must resolve to an empty mapping rather than undefined data."""
    source = _source("deployments/celery/services/deploy_service.py")

    assert 'paths_cfg = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}' in source
    assert 'cfg["resolved_paths"] = dict(paths_cfg)' in source


def test_resolved_paths_are_consumed_from_the_explicit_config_handoff():
    source = _source("deployments/celery/services/deploy_service.py")
    assert 'cfg.get("resolved_paths", {})' in source
    assert 'document_root=cfg.get("document_root") or cfg.get("resolved_paths", {}).get("document_root")' in source
    assert 'static_dir=cfg.get("static_dir") or cfg.get("resolved_paths", {}).get("static_dir")' in source
    assert 'media_dir=cfg.get("media_dir") or cfg.get("resolved_paths", {}).get("media_dir")' in source


def test_orchestrator_failures_preserve_structured_error_metadata_for_terminal_events():
    source = _source("deployments/core/orchestrator.py")
    assert '"error_code": exc.code' in source
    assert '"error_category": exc.category' in source
    assert '"technical_message": exc.technical_message' in source

def test_activation_callback_is_forwarded_through_the_service_orchestrator_boundary():
    source = _source("deployments/celery/services/deploy_service.py")
    assert "*, cfg: dict, activation_callback=None," in source
    assert "cfg=cfg, activation_callback=activation_callback," in source
    assert "activation_callback=activation_callback," in source

def test_revision_snapshot_is_local_and_catalog_warning_uses_service_from_deploy_item():
    """Catalog build normalization must not reference undefined legacy locals."""
    source = _source("deployments/celery/services/deploy_service.py")

    assert "revision_config =" not in source
    assert 'revision_snapshot = (' in source
    assert 'materialize_revision_config(deploy_item.revision)' in source
    assert 'using immutable revision Dockerfile for build. deployment=%s service=%s' in source
    assert '                    deploy_item.pk,\n                    deploy_item.service.pk,\n' in source

def test_execute_swarm_deployment_does_not_reference_process_local_revision_snapshot():
    """The orchestration boundary must consume cfg, not _process_deployment locals."""
    source = _source("deployments/celery/services/deploy_service.py")
    start = source.index("    def _execute_swarm_deployment(")
    end = source.index("    def _execute_native_swarm_lifecycle(", start)
    method_source = source[start:end]

    assert "revision_snapshot" not in method_source
    assert 'cfg.get("source_kind")' in method_source

def test_process_deployment_uses_deploy_service_scope_for_catalog_source():
    """The process boundary must not reference an undefined local ``service``."""
    source = _source("deployments/celery/services/deploy_service.py")
    start = source.index("    def _process_deployment(")
    end = source.index("    def _execute_swarm_deployment(", start)
    process_source = source[start:end]

    assert 'getattr(service, "source_kind", "")' not in process_source
    assert 'getattr(deploy_item.service, "source_kind", "")' in process_source


def test_recoverable_native_failure_preserves_owned_retry_pending_state():
    source = _source("deployments/celery/services/deploy_service.py")
    start = source.index("        except Exception as exc:", source.index("def _execute_locked("))
    end = source.index("    def _process_deployment(", start)
    failure_path = source[start:end]

    assert "and not translated.recoverable" in failure_path
    assert 'stage="retry_pending"' in failure_path
    assert "execution_task_id=str(task_id)" in failure_path
    assert "service__task_id=str(task_id)" in failure_path
    assert "if retry_pending_owned:" in failure_path
    assert failure_path.index("if retry_pending_owned:") < failure_path.index(
        "ServiceStateManager.sync_legacy_failure(service_id, deploy_id=deploy_item.pk)"
    )


def test_exhausted_owned_retry_marks_revision_failed_at_final_task_boundary():
    source = _source("deployments/celery/tasks.py")
    start = source.index("def _finalize_owned_deployment_failure(")
    end = source.index("# App deploy / stop", start)
    finalizer = source[start:end]

    assert "mark_revision_failed(deploy_item.revision_id)" in finalizer
    assert finalizer.index("deploy_item.status == DeploymentStatusChoices.FAILED") < finalizer.index(
        "mark_revision_failed(deploy_item.revision_id)"
    )


def test_docker_source_inspection_does_not_downgrade_catalog_identity():
    source = _source("deployments/celery/services/deploy_service.py")
    assert 'revision_source_kind = str(' in source
    assert 'if revision_source_kind == "catalog"' in source
    assert 'else docker_source_resolution.source_kind' in source


def test_catalog_deployments_bypass_tenant_docker_source_detection():
    source = _source("deployments/celery/services/deploy_service.py")
    assert 'is_catalog_source = revision_source_kind == "catalog"' in source
    assert 'and not is_catalog_source:' in source
    assert 'elif platform == "docker" and getattr(deploy_item, "zip_file", None) and is_catalog_source:' in source
    assert 'cfg["source_kind"] = "catalog"' in source
    assert '["revision_build_files"]' in source or 'revision_build_files' in source


def test_catalog_deployments_never_fall_back_to_legacy_archive_dockerfile():
    source = _source("deployments/celery/services/deploy_service.py")
    start = source.index("        if docker_source_resolution is not None:")
    end = source.index("        DeploymentValidator.validate_for_deploy", start)
    block = source[start:end]

    catalog_branch = block.index("        elif is_catalog_source:")
    archive_branch = block.index("        elif str(cfg.get(\"dockerfile_source\")", catalog_branch)

    assert "Never fall back to the legacy Deploy ZIP here" in block[catalog_branch:archive_branch]
    assert block[catalog_branch:].find("pass") >= 0
