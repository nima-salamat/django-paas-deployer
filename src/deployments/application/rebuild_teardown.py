"""Owned runtime teardown required before a deployment rebuild is queued."""

from __future__ import annotations

import logging
from collections.abc import Callable


class RebuildRuntimeTeardown:
    """Remove a previous runtime while preserving database ownership checks."""

    def __init__(
        self,
        *,
        database_deployer_factory: Callable,
        runtime_factory: Callable,
        remove_image: Callable[[str], object],
        canonical_image_ref: Callable[[str, str], str],
        logger: logging.Logger,
    ) -> None:
        self.database_deployer_factory = database_deployer_factory
        self.runtime_factory = runtime_factory
        self.remove_image = remove_image
        self.canonical_image_ref = canonical_image_ref
        self.logger = logger

    def execute(self, *, service, container_name: str, is_database: bool) -> Exception | None:
        """Retry owned runtime deletion and return the final failure, if any."""
        teardown_error = None
        for attempt in range(1, 3):
            try:
                if is_database:
                    self.database_deployer_factory().remove(
                        container_name,
                        service_id=str(service.pk),
                    )
                else:
                    self.runtime_factory().remove_service_group(str(service.pk))
                teardown_error = None
                break
            except Exception as exc:
                teardown_error = exc
                self.logger.warning(
                    "rebuild teardown attempt %s/2 failed for '%s': %s",
                    attempt,
                    container_name,
                    exc,
                )

        if teardown_error is not None and not is_database:
            # Do not use generic container deletion as a fallback: it would
            # bypass DBDeployer's platform and owner-label checks.
            try:
                self.runtime_factory().remove_service_group(str(service.pk))
                self.remove_image(container_name)
                self.remove_image(self.canonical_image_ref(container_name, "latest"))
                teardown_error = None
            except Exception as exc:
                self.logger.exception(
                    "rebuild teardown final cleanup failed for '%s'",
                    container_name,
                )
                teardown_error = exc
        return teardown_error
