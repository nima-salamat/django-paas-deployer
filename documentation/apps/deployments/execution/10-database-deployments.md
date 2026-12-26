# Database Deployments

Managed database services share the common Service -> ServiceRevision -> Deploy -> deployments lifecycle but retain specialized engine setup/readiness.

## Database domain

Database resources/bindings/credentials are owned by [apps/services/](../../services/README.md). Deploy records and database API controls are owned by [apps/deploy/](../../deploy/README.md).

## Execution

deployments.celery.tasks.run_db_deploy and `DBDeployer` retain the common database execution flow. Engine configuration lives under `deployments/database`: `configuration.py` owns validation and stable defaults, and `engines.py` selects image, port, environment, and command policy for MySQL, MariaDB, PostgreSQL, MongoDB, Redis, and Oracle. `db_deployer.py` re-exports the previous helper names and coordinates persistent-volume handling, runtime readiness, and MySQL credential reconciliation. The shared deployment lifecycle and ownership contract remains in deployments/ and Service revisioning.

## Runtime

Managed database engines run through the runtime architecture documented in 05-runtime-and-swarm.md. MySQL/MariaDB credential reconciliation targets the actual ready runtime task.

## Storage

Database volumes are persistent and registry-backed. force_reinit is an explicit destructive operation.

## Source map

- src/deployments/celery/tasks.py
- src/deployments/core/db_deployer.py
- src/deployments/database/configuration.py
- src/deployments/database/engines.py
- src/deployments/core/swarm.py
- src/services/revisioning.py
- src/deployments/core/state/locks.py
- src/deployments/common/state_machine.py
- documentation/apps/services/
- documentation/apps/deploy/


## MySQL/MariaDB execution helpers

MySQL-specific readiness probes, SQL client selection, transport checks, and
credential reconciliation live in `deployments/database/mysql.py`. The module
depends on the shared `database/execution.py` cancellation and worker-ownership
checkpoint. `DBDeployer` remains the stable deployment orchestrator and
re-exports the existing private helper names for compatibility; it still owns
Swarm mutation, persistent-volume handling, and failure recovery.
