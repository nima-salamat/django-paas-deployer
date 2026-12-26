"""Django infrastructure composition for rebuild runtime teardown.

The API/application layer depends on RebuildRuntimeTeardown, not concrete
Docker/Swarm managers. This factory is the composition root that binds the
application operation to the managed runtime adapters.
"""

from __future__ import annotations

import logging

from deployments.application.rebuild_teardown import RebuildRuntimeTeardown


def create_rebuild_runtime_teardown(*, logger: logging.Logger) -> RebuildRuntimeTeardown:
    """Create the owner-aware teardown operation with production adapters."""
    from deployments.common.docker_identity import canonical_image_ref
    from deployments.core.db_deployer import DBDeployer
    from deployments.core.manager.image_manager import Image
    from deployments.core.swarm import SwarmRuntime

    return RebuildRuntimeTeardown(
        database_deployer_factory=DBDeployer,
        runtime_factory=SwarmRuntime,
        remove_image=Image.remove_by_name,
        canonical_image_ref=canonical_image_ref,
        logger=logger,
    )
