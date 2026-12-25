"""Database engine configuration validation and safe defaults."""

from __future__ import annotations

import re
from typing import Any

from deployments.core.exceptions import DeploymentError


_DB_IMAGES: dict[str, str] = {
    "mysql": "mysql:8.0.36",
    "mariadb": "mariadb:11",
    "postgresql": "postgres:16-alpine",
    "mongodb": "mongo:7",
    "redis": "redis:7-alpine",
    "oracle": "gvenzl/oracle-xe:21-slim",
}


DB_PLATFORMS: frozenset[str] = frozenset(_DB_IMAGES.keys())


_DEFAULT_PORTS: dict[str, int] = {
    "mysql": 3306,
    "mariadb": 3306,
    "postgresql": 5432,
    "mongodb": 27017,
    "redis": 6379,
    "oracle": 1521,
}


SENSITIVE_CONFIG_KEYS: frozenset[str] = frozenset({
    "password",
    "root_password",
    "username",
})


MUTABLE_DB_CONFIG_KEYS: frozenset[str] = frozenset({
    "root_password",
    "password",
    "username",
    "database",
    "port",
    "env",
})


_REQUIRED_FIELDS: dict[str, list[str]] = {
    "mysql": ["root_password"],
    "mariadb": ["root_password"],
    "postgresql": ["password"],
    "mongodb": ["username", "password"],
    "redis": [],
    "oracle": ["password"],
}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def validate_db_config(
    platform: str,
    cfg: dict[str, Any],
) -> list[str]:

    errors: list[str] = []

    if platform not in DB_PLATFORMS:
        return [f"Unsupported database platform '{platform}'."]

    # ------------------------------------------------------------------------
    # MySQL / MariaDB
    # ------------------------------------------------------------------------

    if platform in ("mysql", "mariadb"):

        root_password = _clean(
            cfg.get("root_password") or cfg.get("password")
        )

        if not root_password:
            errors.append(
                "MySQL/MariaDB requires a non-empty "
                "'root_password' or 'password'."
            )

        username = _clean(cfg.get("username"))

        if username:

            if username.lower() == "root":
                errors.append(
                    "Do not use 'root' as the application username. "
                    "Use a separate application user."
                )

            if not _clean(cfg.get("password")) and not root_password:
                errors.append(
                    "A password is required when username is provided."
                )

    # ------------------------------------------------------------------------
    # PostgreSQL
    # ------------------------------------------------------------------------

    elif platform == "postgresql":

        if not _clean(cfg.get("password")):
            errors.append(
                "PostgreSQL requires a non-empty 'password'."
            )

    # ------------------------------------------------------------------------
    # MongoDB
    # ------------------------------------------------------------------------

    elif platform == "mongodb":

        if not _clean(cfg.get("username")):
            errors.append(
                "MongoDB requires 'username'."
            )

        if not _clean(cfg.get("password")):
            errors.append(
                "MongoDB requires 'password'."
            )

    # ------------------------------------------------------------------------
    # Oracle
    # ------------------------------------------------------------------------

    elif platform == "oracle":

        if not _clean(cfg.get("password")):
            errors.append(
                "Oracle requires 'password'."
            )

    # ------------------------------------------------------------------------
    # Port
    # ------------------------------------------------------------------------

    port = cfg.get("port")

    if port is not None:

        try:
            port_int = int(port)

            if not 1 <= port_int <= 65535:
                errors.append(
                    f"port {port_int} is outside valid range 1-65535."
                )

        except (TypeError, ValueError):
            errors.append(
                f"port '{port}' is not a valid integer."
            )

    # ------------------------------------------------------------------------
    # MySQL database name
    # ------------------------------------------------------------------------

    if platform in ("mysql", "mariadb"):

        database = _clean(cfg.get("database"))

        reserved = {
            "mysql",
            "sys",
            "information_schema",
            "performance_schema",
        }

        if database.lower() in reserved:
            errors.append(
                f"database '{database}' is reserved by MySQL/MariaDB."
            )

    return errors
