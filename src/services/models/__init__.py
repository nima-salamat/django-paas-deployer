"""Service domain models.

Historically this was a single ``services/models.py`` module. It is now a
package split by cohesive responsibility. The package ``__init__`` re-exports
every public name so existing imports such as ``from services.models import
Service`` keep working unchanged.

Django registers models by importing this package (``services.models``); every
submodule is imported here, so app-label inference (``services``), model names,
table names and migration history are all preserved.
"""

from .networking import (
    PrivateNetwork,
    ServiceEndpoint,
    ServicePortReservation,
    ServiceNetworkAttachment,
)
from .service import (
    MAX_SERVICE_PROCESS_REPLICAS,
    Service,
    ServiceProcess,
)
from .revision import (
    ServiceRevision,
    revision_artifact_path,
)
from .environment import ServiceEnvironmentVariable
from .secrets import (
    ServiceSecret,
    ServiceSecretVersion,
)
from .database import (
    DatabaseResource,
    DatabaseCredential,
    ServiceDatabaseBinding,
)
from .storage import Volume
from .sharing import (
    ServiceShare,
    ServiceShareMember,
    ServiceShareEvent,
)
from .shell import (
    ShellSession,
    ShellAuditEvent,
)
from .billing import (
    ServiceBillingSession,
    ServiceBillingTransaction,
    ServiceBillingConfig,
)

__all__ = [
    "PrivateNetwork",
    "Service",
    "MAX_SERVICE_PROCESS_REPLICAS",
    "ServiceProcess",
    "ServiceRevision",
    "revision_artifact_path",
    "ServiceEnvironmentVariable",
    "ServiceSecret",
    "ServiceSecretVersion",
    "ServiceEndpoint",
    "ServicePortReservation",
    "ServiceNetworkAttachment",
    "DatabaseResource",
    "DatabaseCredential",
    "ServiceDatabaseBinding",
    "Volume",
    "ServiceShare",
    "ServiceShareMember",
    "ServiceShareEvent",
    "ShellSession",
    "ShellAuditEvent",
    "ServiceBillingSession",
    "ServiceBillingTransaction",
    "ServiceBillingConfig",
]
