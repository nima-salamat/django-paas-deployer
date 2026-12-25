"""Engine-specific database runtime environment and command policies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .configuration import _clean, _DB_IMAGES, _DEFAULT_PORTS
from deployments.core.exceptions import DeploymentError


def _mysql_env(cfg: dict[str, Any]) -> dict[str, str]:
    """
    Build environment for MySQL/MariaDB.

    ONLY root credentials (and optional database name) go into env.
    These are used by the official entrypoint solely on FIRST init of
    an empty data volume.

    Application username/password are NEVER passed as env vars.
    They are always created/updated by _reconcile_mysql_credentials
    after the server is ready — same path for new and existing volumes.
    """

    root_password = _clean(
        cfg.get("root_password") or cfg.get("password")
    )
    database = _clean(cfg.get("database"))

    if not root_password:
        raise DeploymentError(
            "MySQL/MariaDB requires a non-empty root_password "
            "(or password).",
            stage="validation",
            details={"platform": "mysql"},
        )

    env: dict[str, str] = {
        "MYSQL_ROOT_PASSWORD": root_password,
        # MariaDB official image also accepts this alias
        "MARIADB_ROOT_PASSWORD": root_password,
    }

    if database:
        env["MYSQL_DATABASE"] = database
        env["MARIADB_DATABASE"] = database

    # MYSQL_USER / MYSQL_PASSWORD intentionally omitted.

    return env


def _postgres_env(cfg: dict[str, Any]) -> dict[str, str]:
    password = _clean(cfg.get("password"))

    if not password:
        raise DeploymentError(
            "PostgreSQL requires a non-empty password.",
            stage="validation",
            details={"platform": "postgresql"},
        )

    env = {
        "POSTGRES_PASSWORD": password,
    }

    username = _clean(cfg.get("username"))
    database = _clean(cfg.get("database"))

    if username:
        env["POSTGRES_USER"] = username

    if database:
        env["POSTGRES_DB"] = database

    return env


def _mongo_env(cfg: dict[str, Any]) -> dict[str, str]:
    username = _clean(cfg.get("username")) or "root"
    password = _clean(cfg.get("password"))

    if not password:
        raise DeploymentError(
            "MongoDB requires a non-empty password.",
            stage="validation",
            details={"platform": "mongodb"},
        )

    env = {
        "MONGO_INITDB_ROOT_USERNAME": username,
        "MONGO_INITDB_ROOT_PASSWORD": password,
    }

    database = _clean(cfg.get("database"))

    if database:
        env["MONGO_INITDB_DATABASE"] = database

    return env


def _redis_env(cfg: dict[str, Any]) -> dict[str, str]:
    return {}


def _redis_command(cfg: dict[str, Any]) -> list[str]:
    """Start Redis with its RDB file on the registry-backed /data volume."""
    command = [
        "redis-server",
        "--dir",
        "/data",
        "--dbfilename",
        "dump.rdb",
    ]
    password = _clean(cfg.get("password"))
    if password:
        command.extend(["--requirepass", password])
    return command


def _oracle_env(cfg: dict[str, Any]) -> dict[str, str]:
    password = _clean(cfg.get("password"))

    if not password:
        raise DeploymentError(
            "Oracle requires a non-empty password.",
            stage="validation",
            details={"platform": "oracle"},
        )

    return {
        "ORACLE_PASSWORD": password,
        "ORACLE_PWD": password,
    }


_ENV_BUILDERS: dict[str, Any] = {
    "mysql": _mysql_env,
    "mariadb": _mysql_env,
    "postgresql": _postgres_env,
    "mongodb": _mongo_env,
    "redis": _redis_env,
    "oracle": _oracle_env,
}


@dataclass(frozen=True)
class DatabaseEngineStrategy:
    """Engine-specific image, port, environment, and command policy."""

    name: str
    image: str
    port: int
    build_environment: Callable[[dict[str, Any]], dict[str, str]]
    build_command: Callable[[dict[str, Any]], Any] | None = None

    def environment(self, config: dict[str, Any]) -> dict[str, str]:
        return self.build_environment(config)

    def command(self, config: dict[str, Any]) -> Any:
        return self.build_command(config) if self.build_command else None


ENGINE_STRATEGIES: dict[str, DatabaseEngineStrategy] = {
    "mysql": DatabaseEngineStrategy("mysql", _DB_IMAGES["mysql"], _DEFAULT_PORTS["mysql"], _mysql_env),
    "mariadb": DatabaseEngineStrategy("mariadb", _DB_IMAGES["mariadb"], _DEFAULT_PORTS["mariadb"], _mysql_env),
    "postgresql": DatabaseEngineStrategy("postgresql", _DB_IMAGES["postgresql"], _DEFAULT_PORTS["postgresql"], _postgres_env),
    "mongodb": DatabaseEngineStrategy("mongodb", _DB_IMAGES["mongodb"], _DEFAULT_PORTS["mongodb"], _mongo_env),
    "redis": DatabaseEngineStrategy("redis", _DB_IMAGES["redis"], _DEFAULT_PORTS["redis"], _redis_env, _redis_command),
    "oracle": DatabaseEngineStrategy("oracle", _DB_IMAGES["oracle"], _DEFAULT_PORTS["oracle"], _oracle_env),
}

_ENV_BUILDERS = {name: strategy.environment for name, strategy in ENGINE_STRATEGIES.items()}
