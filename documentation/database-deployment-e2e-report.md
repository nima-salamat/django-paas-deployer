# Database deployment E2E report

## Evidence source and current status

This report describes the tenant database Service lifecycle test in `src/deployments/tests/integration/test_database_deployment_e2e.py` and the matrix in [`.github/workflows/database-deployment-e2e.yml`](../.github/workflows/database-deployment-e2e.yml).

The test requires a local Docker daemon and an active Swarm manager. It enters the real `run_db_deploy` Celery task via `run_db_deploy.apply(...)`; the task performs the lifecycle claim/fencing and delegates provisioning to `DBDeployer`. Database workloads are applied as Swarm services/tasks. This is not a classic standalone-container deployment test and does not use `SWARM_ENABLED=0` as a backend selector.

Latest inspected workflow run: [50281803090](https://github.com/nima-salamat/django-paas-deployer/actions/runs/50281803090), created 2026-12-18, completed with conclusion **failure**, on source commit `9f6f6fda0c925ec5ad5019b758eb652d51bacf95`.

## Engine matrix

| Engine | Runtime image family | Provisioning path | Latest run result |
|---|---|---|---|
| MariaDB | MariaDB | `run_db_deploy` -> `DBDeployer` -> Swarm service | Failed |
| MySQL | MySQL | `run_db_deploy` -> `DBDeployer` -> Swarm service | Failed |
| PostgreSQL | PostgreSQL | `run_db_deploy` -> `DBDeployer` -> Swarm service | Failed |
| MongoDB | MongoDB | `run_db_deploy` -> `DBDeployer` -> Swarm service | Failed |
| Redis | Redis | `run_db_deploy` -> `DBDeployer` -> Swarm service | Failed |

All five matrix jobs completed and failed. Oracle is not part of this CI matrix; its runtime lifecycle is not verified by this report.

## What each scenario attempts

Each matrix job creates an isolated tenant, database Plan, private network, database Service and Deploy record. It invokes the actual `run_db_deploy` task with a real task ID and local Docker daemon. The code path exercises the lifecycle claim and generation fence, immutable revision creation, credential materialization, image resolution, registry-backed data-volume provisioning, Swarm service startup and Service activation.

After deployment, the test attempts to:

- Confirm that the runtime task carries the expected managed database, Service, Deploy and test-run identity.
- Confirm that the engine's default data directory is mounted from the matching registry-owned volume.
- Perform an authenticated write/read using the database engine's own client executable.
- Stop the database through the Service lifecycle stop path.
- Deploy a second revision while reusing the same registry volume.
- Read the original marker after replacement, proving persistence across service/task replacement.
- Stop and delete the Service through owner-checked runtime cleanup, then verify the service, Docker volume and registry record are removed.

The storage probe image is digest-pinned and preloaded by the workflow. Local Docker volumes advertise monitored/logical capacity only; this matrix does not claim physical hard-quota enforcement.

## Ownership and cleanup

Database service/task resources and registry volumes carry managed ownership labels and Service/Deploy identity. Replacing or removing an existing database workload validates its managed labels, DB platform identity and Service ownership before mutation. Historical database resources with the previous platform labels can be handled only through the strict migration identity path; an explicit owner mismatch is rejected.

Test cleanup is scoped to the unique test Service, registry volume identity and test-run-labelled network. If ownership cannot be proven, the resource is preserved rather than deleted by name alone.

## Current failure diagnosis

All five engine jobs failed with the same source error:

```text
NameError: name '_env_bool' is not defined
src/deployments/core/swarm.py
SwarmRuntime._apply_local_volume_pin()
```

The method calls `_env_bool("SWARM_LOCAL_VOLUME_PIN", True)`, but the current module does not define or import that helper. The error prevents the Swarm local-volume placement path from completing, so none of the five database scenarios has a successful E2E result in the inspected run.

Each job also logged `network ownership mismatch; resource preserved` during cleanup. The cleanup guard preserved the network because ownership verification did not match; the run log does not provide enough evidence to infer the underlying label mismatch. This must be investigated separately from the missing helper.

This report records an implementation failure, not a limitation of a legacy runtime. Fix the source issue and rerun the matrix before marking any engine as verified.

## Boundaries

This matrix verifies only what its real test path executes. It does not establish:

- Oracle XE deployment behavior;
- backup/restore or point-in-time recovery;
- physical disk quota enforcement;
- multi-node shared-storage semantics or cross-node data placement;
- public HTTP database-management endpoint behavior (the test enters at the Celery task/DBDeployer boundary).

A successful future matrix run would be evidence for the listed database Service lifecycle and persistence contracts, not proof of every database feature or every storage guarantee.
