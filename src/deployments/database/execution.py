"""Shared cancellation and worker-ownership fences for database operations."""
from __future__ import annotations

from collections.abc import Callable

from deployments.common.exceptions import (
    DeploymentCancelled,
    StaleDeploymentWorkerError,
)


def _db_execution_checkpoint(
    *,
    cancel_check: Callable[[], bool] | None = None,
    ownership_check: Callable[[], bool] | None = None,
    stage: str = "database",
) -> None:
    """Enforce cancellation and worker fencing at database lifecycle boundaries."""
    if ownership_check is not None and not ownership_check():
        raise StaleDeploymentWorkerError(
            "Database deployment execution ownership was lost.",
            stage=stage,
            details={"stage": stage, "ownership_lost": True},
        )
    if cancel_check is not None and cancel_check():
        raise DeploymentCancelled(
            "Database deployment was cancelled.",
            stage="cancelled",
            details={"stage": stage},
        )


__all__ = ["_db_execution_checkpoint"]
