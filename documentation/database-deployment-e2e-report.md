# Database deployment E2E report

## Evidence status

This document describes the opt-in Docker integration matrix for tenant-owned database Services. The workflow is triggered on pushes and pull requests targeting `master`, and can also be dispatched manually.

**Execution status for this revision:** pending GitHub Actions results. A database engine is not marked verified until its matrix job has completed successfully and the retained test log confirms the full scenario.

Workflow: https://github.com/nima-salamat/django-paas-deployer/actions/workflows/database-deployment-e2e.yml

## Engine matrix

| Engine | Runtime image family | Provisioning path | Execution status |
|---|---|---|---|
| MariaDB | `mariadb:11` | `run_db_deploy` → `DBDeployer` | Pending Actions result |
| MySQL | `mysql:8.0.36` | `run_db_deploy` → `DBDeployer` | Pending Actions result |
| PostgreSQL | `postgres:16-alpine` | `run_db_deploy` → `DBDeployer` | Pending Actions result |
| MongoDB | `mongo:7` | `run_db_deploy` → `DBDeployer` | Pending Actions result |
| Redis | `redis:7-alpine` | `run_db_deploy` → `DBDeployer` | Pending Actions result |

Oracle XE is intentionally not included in this first CI matrix because its image distribution, initialization time and resource requirements need a separate runner contract.

## What each scenario verifies

Each matrix job creates an isolated tenant, DB Plan, private network, database Service and Deploy record. It then executes the actual `run_db_deploy` Celery task locally with a real task ID and a real local Docker daemon. The task performs the same lifecycle claim, generation fence, immutable revision creation, credential materialization, database image pull, registry-backed data-volume provisioning, container startup and Service activation used by the application.

After the first deployment, the test:

- Confirms the Docker container carries managed database, service, deployment and test-run labels.
- Confirms the engine's default data path is mounted from the matching registry-owned Docker volume.
- Performs an engine-native authenticated write and read through the database's own client executable.
- Stops the database through the Service lifecycle stop path.
- Deploys a second revision while reusing the same registry volume.
- Reads the original marker after the replacement container starts, proving that data survived container replacement.
- Stops and deletes the Service through owner-checked runtime cleanup, then verifies the container, Docker volume and registry row are gone.

The storage probe image is digest-pinned and preloaded by the workflow. Local Docker volumes advertise monitored logical capacity only; this matrix does not claim physical hard-quota enforcement.

## Ownership and safety

Database containers are now labelled with both the canonical `service.id` and `passdeployer.service` identity, plus deployment identity. Replacing or removing an existing DB container validates its PassDeployer managed label, DB platform type, platform identity and service ownership before stopping or deleting it. A strict legacy identity path remains for older managed DB containers that have the previous platform labels but no service ID; any explicit mismatched owner is rejected.

Test cleanup is scoped to the unique test Service, registry volume identity and network test-run label. An ownership mismatch is reported and the resource is preserved rather than deleted by name alone.

## Boundaries

This matrix exercises the classic Docker backend (`SWARM_ENABLED=0`). It does not verify Swarm database services, Oracle XE, backup/restore, point-in-time recovery, physical quota enforcement, or multi-node volume placement. It also does not prove a public HTTP database-management endpoint contract; the task and DBDeployer runtime path are exercised directly.

A passing matrix result is evidence for the listed engine lifecycle contracts, not a claim that all database operations or all production storage guarantees have been implemented.
