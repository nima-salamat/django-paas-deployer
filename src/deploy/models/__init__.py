"""Deploy application models.

Split from a single ``deploy/models.py`` module into a package grouped by
responsibility. ``__init__`` re-exports every public name so existing imports
such as ``from deploy.models import Deploy`` remain valid. Django registers
models by importing this package; the app label (``deploy``), model names,
table names and migration history are unchanged.
"""

from .deployment import (
    DeploymentStatusChoices,
    RollbackStatusChoices,
    CleanupStatusChoices,
    DeploymentResourceStateChoices,
    ReleaseStatusChoices,
    Deploy,
    DeploymentResource,
    zip_file_path,
)
from .release import Release
from .artifacts import (
    BuildArtifact,
    BuildCacheArtifact,
    BuildCacheQuota,
)
from .events import (
    DeploymentEventOutbox,
    DeployLog,
)
from .base_images import (
    BaseRuntimeImageLease,
    BaseRuntimeImage,
)
from .infrastructure import (
    SwarmCluster,
    SwarmNode,
)

__all__ = [
    "zip_file_path",
    "DeploymentStatusChoices",
    "RollbackStatusChoices",
    "CleanupStatusChoices",
    "DeploymentResourceStateChoices",
    "ReleaseStatusChoices",
    "BuildArtifact",
    "Release",
    "Deploy",
    "DeploymentResource",
    "DeploymentEventOutbox",
    "DeployLog",
    "BuildCacheArtifact",
    "BuildCacheQuota",
    "BaseRuntimeImageLease",
    "BaseRuntimeImage",
    "SwarmCluster",
    "SwarmNode",
]
