from types import SimpleNamespace

from deploy.api_config import (
    _db_credential_audit,
    _normalize_db_credentials,
    _parse_deploy_config,
    _resolve_platform,
)


def test_deploy_api_platform_routing_uses_the_service_plan():
    deploy = SimpleNamespace(
        config={"platform": "postgresql"},
        service=SimpleNamespace(plan=SimpleNamespace(platform="mysql")),
    )

    assert _resolve_platform(deploy) == "mysql"


def test_mysql_credential_alias_and_audit_do_not_expose_secret_values():
    normalized = _normalize_db_credentials(
        {"password": "secret-value", "username": "app"},
        "mysql",
    )

    assert normalized["root_password"] == "secret-value"
    assert normalized["password"] == "secret-value"
    audit = _db_credential_audit(normalized)
    assert audit["root_password"] is True
    assert "secret-value" not in str(audit)


def test_deploy_api_config_parser_keeps_legacy_double_encoded_values():
    assert _parse_deploy_config('"{\\"platform\\": \\"postgresql\\"}"') == {
        "platform": "postgresql",
    }
