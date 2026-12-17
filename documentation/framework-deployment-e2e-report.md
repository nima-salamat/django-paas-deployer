# Framework deployment E2E report

## Scope and evidence status

This report describes the opt-in Docker integration matrix for the framework deployment path. It intentionally distinguishes tests that are implemented from tests that have completed on a real Docker daemon.

**Evidence status at this revision:** the `Framework deployment E2E` GitHub Actions workflow was triggered by the push to `master` after the workflow gained a `push` trigger. Its per-framework jobs were still in progress when this report was prepared. No framework is marked as passed until its individual Actions job and retained test log confirm completion.

Workflow: https://github.com/nima-salamat/django-paas-deployer/actions/workflows/framework-deployment-e2e.yml

## Scenario matrix

| Scenario | Runtime exercised | Database | Execution status |
|---|---|---|---|
| Plain PHP | PHP + Apache | MariaDB | Pending Actions result |
| Laravel | Laravel + PHP/Apache | MariaDB | Pending Actions result |
| Django WSGI | Gunicorn WSGI | PostgreSQL | Pending Actions result |
| Django ASGI | Uvicorn ASGI | PostgreSQL | Pending Actions result |
| FastAPI | Uvicorn | PostgreSQL | Pending Actions result |
| Flask | Gunicorn | PostgreSQL | Pending Actions result |

Each matrix entry uses a separate GitHub Actions job, run identifier, Docker network, test tenant, application service, database container, and persistent database volume.

## What the real Docker test covers

The test invokes `DeploymentOrchestrator.deploy()` and the repository's Dockerfile generation, base-image resolution, network preparation, registry-backed volume preparation, image build, container creation, application readiness check, and replacement/rollback code.

For each framework scenario it verifies:

- A real runtime image is built and a real container is started by the deployment orchestrator.
- The application responds to an HTTP readiness request through a published host port.
- The application can communicate with a real PostgreSQL or MariaDB container.
- The application endpoint performs database create/read/update/delete operations and confirms a persistent marker row.
- The application container has the configured Docker restart policy.
- The application's registered PaaS volume is created through `VolumeMountManager`, is labelled with exact registry and test-run ownership, is mounted at `/data`, and preserves a file across stop/start, database restart, and deployment replacement.
- Stop is executed through `StopService`; restart is executed through the real `restart_service` Celery task and lifecycle-generation/state transition contract.
- A changed application source is redeployed for every framework scenario and returns the new health response and environment marker.
- A replacement with a deliberately invalid readiness path fails health validation and exercises the orchestrator's rollback to the previous healthy runtime.
- FastAPI additionally exercises recovery after killing its PID 1 process, verifying the Docker restart policy starts a fresh process.

The application test database containers and their database volumes are separate from the control-plane PostgreSQL/Redis services used by Django and Celery.

The GitHub Actions job explicitly preloads the exact digest-pinned `DOCKER_STORAGE_PROBE_IMAGE` before deployment tests. This is intentional: production volume preflight does not silently pull helper images; it fails closed when the operator's configured trusted probe image is absent. The test job satisfies that documented prerequisite without weakening the production safety contract.

## Ownership and cleanup

Every per-scenario resource receives a unique `passdeployer.test_run` label. Cleanup first discovers containers using that exact label and then verifies the label before removal. The application volume is removed through the ownership-aware Docker volume manager with the registry volume ID, user ID, service ID, and test-run ID. The database volume and test network are separately label-checked. If ownership cannot be proven or a volume remains attached, cleanup reports a failure and preserves the resource rather than deleting by name alone.

The orchestration volume-preparation call forwards `passdeployer.test_run` into `VolumeMountManager.prepare()`; without this propagation the registry-backed Docker volume would not carry the execution identity required for safe cleanup.

## Important boundaries

This matrix is real Docker integration, but it does not yet prove every PaaS control-plane feature:

- The test calls `DeploymentOrchestrator` directly. It does not create an application through the public HTTP API or run the initial deployment through the full `DeployService`/Celery queue path.
- PostgreSQL and MariaDB application containers are created directly by the isolated test harness. The repository's DBDeployer/database-provisioning API is not covered here.
- The stop service and restart task are exercised, but the public service lifecycle HTTP endpoints are not.
- The negative replacement tests the orchestrator's container rollback. It is not a test of the separate immutable Release rollback workflow.
- The matrix sets `SWARM_ENABLED=0`; it verifies the legacy Docker runtime, not Swarm.
- Local Docker volumes advertise `MONITORED_ONLY` logical capacity. This is not evidence of physical hard-quota enforcement.
- The application volume is registry-backed and ownership-checked; the independent database data volume is a test-owned Docker volume used to verify database persistence.

These exclusions are deliberate and should remain visible in any release-readiness summary.

## Follow-up

After the Actions run finishes, update the scenario table with the actual conclusion for every job, link any retained artifact, and record failure diagnostics and the commit SHA. A scenario that is skipped, cancelled, or not yet run must remain unverified.
