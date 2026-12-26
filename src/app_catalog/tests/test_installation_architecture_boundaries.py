from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _source(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_ready_app_installation_services_remain_compatible_facade():
    facade = _source("app_catalog", "services.py")
    planner = _source("app_catalog", "installation_planning.py")
    materializer = _source("app_catalog", "materializer.py")

    for name in (
        "ApplicationNameConflict",
        "InstalledApplicationPlan",
        "prepare_application_resolution",
        "_resolve_service_plans",
        "resource_summary_for_resolved",
        "application_services_for_cleanup",
        "validate_install_request",
    ):
        assert f"    {name}," in facade
        assert name in planner

    for name in (
        "_create_application_installation",
        "create_application_installation",
        "_render_service_value",
        "_render_secret_value",
        "_database_runtime_config",
    ):
        assert f"    {name}," in facade
        assert name in materializer

    assert "from .installation_planning import (" in materializer
    assert "def _create_application_installation(" not in facade
    assert "def prepare_application_resolution(" not in facade


def test_ready_app_materializer_consumes_resolved_installation_plan():
    materializer = _source("app_catalog", "materializer.py")
    planner = _source("app_catalog", "installation_planning.py")

    assert "prepare_application_resolution(" in materializer
    assert "_resolve_service_plans(" in materializer
    assert "def validate_install_request(" in planner
    assert "def _create_application_installation(" in materializer


def test_ready_app_plan_lookup_is_owned_by_planner_and_reexported_by_materializer():
    planner = _source("app_catalog", "installation_planning.py")
    materializer = _source("app_catalog", "materializer.py")
    facade = _source("app_catalog", "services.py")

    assert "def _find_plan(" in planner
    assert "    _find_plan," in materializer
    assert "def _find_plan(" not in materializer
    assert "    _find_plan," in facade



def test_ready_app_planner_owns_resource_summary_rendering_helpers():
    planner = _source("app_catalog", "installation_planning.py")
    materializer = _source("app_catalog", "materializer.py")
    facade = _source("app_catalog", "services.py")

    assert "def _display_catalog_component_name(" in planner
    assert "def _render_volume_size(" in planner
    assert "    _display_catalog_component_name," in materializer
    assert "    _render_volume_size," in materializer
    assert "    _render_volume_size," in facade
