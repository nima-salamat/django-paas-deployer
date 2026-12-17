"""Isolated database names shared by the real Docker E2E runner and worker."""

from .settings import *  # noqa: F401,F403

DATABASES["default"].setdefault("TEST", {})["NAME"] = "test_paas_ci"
DATABASES[DEPLOYMENT_LOG_DB_ALIAS].setdefault("TEST", {})["NAME"] = "test_deployment_logs"
