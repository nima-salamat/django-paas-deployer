# Framework deployment E2E report

## Scope and evidence source

This report describes the opt-in framework deployment integration matrix implemented by `src/deployments/tests/integration/test_framework_deployment_e2e.py` and run by [`.github/workflows/framework-deployment-e2e.yml`](../.github/workflows/framework-deployment-e2e.yml).

The test requires `PASSDEPLOYER_FRAMEWORK_E2E=1`, a local Docker Engine and an active Swarm manager. It calls `SwarmRuntime.assert_active()`. It does **not** set `SWARM_ENABLED=0` and it does not exercise a legacy standalone runtime.

The application workload is deployed as a Swarm service. The test enters the retained lower-level `DeploymentOrchestrator.deploy(config)` helper, whose current implementation applies the workload through Swarm services/tasks. The helper is useful for focused build/runtime integration coverage, but it is not the production `DeployService -> DeploymentLifecycleExecutor` lifecycle path.

## Scenario matrix and latest result

Latest inspected workflow run: [50281803038](https://github.com/nima-salamat/django-paas-deployer/actions/runs/50281803038), created 2026-12-18, completed with conclusion **failure**, on source commit `9f6f6fda0c925ec5ad5019b758eb652d51bacf95`.

| Scenario | Application workload | Test database | Run result |
|---|---|---|---|
| Plain PHP | PHP + Apache, Swarm service | MariaDB test container | Failed |
| Laravel | PHP + Apache, Swarm service | MariaDB test container | Failed |
| Django WSGI | Gunicorn WSGI, Swarm service | PostgreSQL test container | Failed |
| Django ASGI | Uvicorn ASGI, Swarm service | PostgreSQL test container | Failed |
| FastAPI | Uvicorn, Swarm service | PostgreSQL test container | Failed |
| Flask | Gunicorn, Swarm service | PostgreSQL test container | Failed |

All six matrix jobs completed and failed. None of the frameworks is verified by this run. A scenario must not be described as passing until a later run completes successfully and its retained job log confirms the full scenario.

## Assertions implemented by the Docker/Swarm test

The following describes the assertions encoded in the test source, not a successful result from the latest workflow. In run 50281803038 every matrix job failed in the local-volume placement path before the full application scenario could complete.

For each scenario, the test is designed to create an isolated tenant, Plan, PrivateNetwork and Service, confirm that the local Docker daemon is an active Swarm manager, and apply the application through the Swarm-only lower-level helper.

The application is a Swarm service and is inspected through `SwarmRuntime`; the test obtains its primary task container to inspect task-level state and labels. It verifies:

- A real application image is built and the application runs as a Swarm service/task.
- The published application endpoint returns the expected health response and run-specific marker.
- The application can communicate with a real test database and its endpoint performs create/read/update/delete operations.
- The PaaS registry-backed application volume is provisioned with the expected ownership labels, mounted at `/data`, and retains a file across stop/start, database restart and application replacement.
- The Swarm service uses the configured `on-failure` restart condition.
- Stop is executed through `StopService`; restart uses the `restart_service` Celery task and lifecycle-generation/state transition contract.
- A changed application source is redeployed and returns the new health response and environment marker.
- A replacement with a deliberately invalid readiness path fails readiness and exercises recovery of the previous healthy Swarm service.
- FastAPI additionally exercises recovery after killing its PID 1 task process and verifies the Swarm restart behavior.

### Important test topology distinction

The application workload is a Swarm service. The auxiliary database used by this framework matrix is **not** provisioned through `DBDeployer` and is not a Swarm database service: the test starts a test-owned Docker container directly and attaches it to the test network. Its independent Docker volume is used to verify database persistence. The PaaS application volume is separate and is allocated through the registry-backed volume path.

The workflow initializes a single-node Swarm manager and preloads the digest-pinned `DOCKER_STORAGE_PROBE_IMAGE`. This satisfies the production storage preflight prerequisite without allowing production code to pull an arbitrary probe image implicitly.

## Ownership and cleanup

Each scenario labels its test-owned resources with a unique `passdeployer.test_run` value. Cleanup discovers resources by test-run identity and verifies ownership before removal. The application registry volume is removed through ownership-aware volume management; the auxiliary database volume and test network are checked separately.

The test is intentionally fail-closed: when ownership cannot be proven, cleanup reports the mismatch and preserves the resource rather than deleting it by name alone. The latest run reported `network ownership mismatch; preserved` during cleanup. The available log does not establish why the network labels failed to match, so this report does not infer a cause.

## Current failure diagnosis

All six jobs failed in the runtime path with the same concrete error:

```text
NameError: name '_env_bool' is not defined
src/deployments/core/swarm.py
SwarmRuntime._apply_local_volume_pin()
```

The method calls `_env_bool("SWARM_LOCAL_VOLUME_PIN", True)`, but the current module does not define or import that helper. This blocks the Swarm volume-placement path before the scenario can complete. The test then separately reports the ownership mismatch described above and preserves the network.

This is a current implementation defect, not evidence that the matrix uses a legacy runtime. It must be fixed in source and the workflow rerun before any scenario can be marked verified.

## Boundaries

This matrix is real Docker/Swarm integration, but it does not establish all production control-plane behavior:

- It calls the lower-level `DeploymentOrchestrator` helper directly. It does not create the application through the public HTTP API or start the initial application deployment through the production `DeployService` / Celery lifecycle executor.
- Its auxiliary database is a test-owned Docker container, not a `DBDeployer`-managed Swarm service.
- It exercises `StopService` and the restart task, but not the complete public service lifecycle HTTP endpoint contract.
- The invalid-readiness replacement exercises the helper's Swarm recovery behavior; it is not an end-to-end test of the separate immutable Release rollback workflow.
- Local Docker volumes advertise logical/monitored capacity. This matrix does not prove physical hard-quota enforcement.
- The six scenarios in the latest run all failed; therefore the integration behavior above is implemented and attempted, not currently verified as passing.

## Re-run and evidence rule

Run the workflow after fixing the source failure. Update the scenario table only from the actual conclusion of each matrix job and its retained artifact. A skipped, cancelled, incomplete or failed job is not verified.
