# deployments

## Purpose

The `deployments` package is the execution engine and infrastructure boundary. It converts immutable service intent into a normalized plan, builds or reuses images, applies runtime resources, proves readiness, activates releases, rolls back failures, cleans owned resources, and reconciles drift.

## Canonical documentation

This directory is the only canonical documentation home for `src/deployments/`. Deep execution contracts live under [execution/](execution/).

## Ownership

| Concern | Owner |
|---|---|
| Desired Service state | `src/services/` |
| Immutable executable revision | `src/services/revisioning.py` |
| Deployment attempt/provenance | `src/deploy/models.py::Deploy` |
| Plan/configuration contracts | `src/deployments/planning/` |
| Lifecycle/worker ownership | `src/deployments/application/` and `src/deployments/celery/` |
| Runtime contracts/adapters | `src/deployments/runtime/` |
| Concrete Docker/Swarm execution | `src/deployments/core/` |
| Reconciliation decisions | `src/deployments/reconciliation/` |

## Execution pipeline

```mermaid
flowchart LR
    S[Service intent] --> R[ServiceRevision]
    R --> D[Deploy]
    D --> P[Configuration + DeploymentPlan]
    P --> B[Build / platform]
    B --> A[Runtime apply]
    A --> H[Readiness]
    H --> X[Activation]
    X --> C[Cleanup / rollback]
    A -. drift/crash .-> Q[Reconciliation]
    Q --> D
```


```text
Service
  -> ServiceRevision
  -> Deploy
  -> configuration/provenance
  -> DeploymentPlan
  -> build/platform selection
  -> runtime selection
  -> apply
  -> readiness
  -> activation
  -> cleanup/rollback
  -> reconciliation/recovery
```

## Non-responsibilities

This package does not own tenant desired state, catalog definitions, plan policy, durable secret values, user identity, or a second persistence model for runtime resources.

## Contract documents

- [System model](execution/01-system-model.md)
- [Request to plan](execution/02-request-to-plan.md)
- [Execution lifecycle](execution/03-execution-lifecycle.md)
- [Build and platforms](execution/04-build-and-platforms.md)
- [Runtime and Swarm](execution/05-runtime-and-swarm.md)
- [Workers, concurrency and state](execution/06-workers-concurrency-and-state.md)
- [Reconciliation and recovery](execution/07-reconciliation-and-recovery.md)
- [Base images](execution/08-base-images.md)
- [Logs, health, rollback and cleanup](execution/09-logs-health-rollback-cleanup.md)
- [Database deployments](execution/10-database-deployments.md)
- [Testing, contracts and invariants](execution/11-testing-contracts-and-invariants.md)
- [Framework deployment E2E evidence and limitations](../../framework-deployment-e2e-report.md)
- [Database deployment E2E evidence and limitations](../../database-deployment-e2e-report.md)
- [Models](models.md)
- [Tests](tests.md)

## Source-surface rule

`src/deployments/` contains substantially more architecture than its Django model surface: lifecycle objects, planning contracts, runtime value objects/protocols, platform strategies, Celery tasks, reconciliation decisions, infrastructure adapters and concrete managers. These non-ORM contracts are first-class documentation surfaces and are inventoried by [COVERAGE.md](../COVERAGE.md).

## Production runtime boundary

All managed application and database deployments use the native
`DeploymentPlan` through `DeploymentLifecycleExecutor`, `RuntimeContract`
and `SwarmRuntimeAdapter`. There is no standalone Docker deploy mode, legacy
`Deploy` facade, or plan-to-legacy-DTO compatibility bridge. Docker Engine is
used for image builds and ownership-checked cleanup, not as a second workload
orchestration backend.

## Reading order

Read this README first, then the execution document matching the change. For cross-app ownership, also read [services](../services/README.md) and [deploy](../deploy/README.md).

## Additional runtime logging modules

- `src/deployments/common/runtime_logging.py` — the shared Docker Fluentd driver configuration and operator-controlled Fluent Bit switch.
- `src/deployments/management/commands/migrate_runtime_log_driver.py` — dry-run-first migration of existing owned Swarm services to Fluent Bit, with a `json-file` rollback option.
- The operational rollout, single-node/multi-node topology and rollback procedure are documented in [Runtime log transport](execution/12-runtime-log-transport.md).

## Management commands

### migrate_runtime_log_driver

Source: `src/deployments/management/commands/migrate_runtime_log_driver.py`.

The command defaults to a dry run and lists PassDeployer-owned Swarm services that need the selected logging driver. `--apply` updates the service TaskTemplate using Docker's version check and increments ForceUpdate so Swarm replaces the task generation. `--driver json-file --apply` is the rollback path. It refuses Fluentd migration while `LOG_INGEST_ENABLED=0`.

### run_log_collector

Source: src/deployments/management/commands/run_log_collector.py.

Runs the persistent runtime-log collector. It discovers managed Swarm services, acquires per-stream leases, catches up recent output, follows live task output, enforces logging policy/rate limits, persists sanitized entries when configured, and publishes realtime events. Lease loss stops a follower so a stale collector cannot continue publishing another collector's stream.


## Additional production modules

Recent lifecycle hardening added these first-class production surfaces:
- `src/deployments/common/deadline.py` — shared wall-clock deadline budgeting for blocking operations.
- `src/deployments/common/event_outbox.py` — durable deployment-event journaling, retry scheduling, and bounded retention of dispatched events.
- `src/deployments/observability.py` — optional OpenTelemetry/Sentry tracing and secret-safe diagnostics.
- `src/deployments/planning/runtime_spec.py` — immutable runtime/provenance snapshot with secret references rather than secret values.
- `src/deployments/planning/policies.py` — typed rollout, health and release-command policy value objects.
- `src/deployments/reconciliation/executor.py` — generation-aware runtime repair executor with ownership fencing.
- `src/deployments/runtime/artifacts.py` — runtime-neutral artifact identity/publication contract and Swarm adapter.


## Docker storage preflight

Managed local-volume creation checks free space on the Docker daemon host, not on the Django/Celery container filesystem. The worker runs the pinned `DOCKER_STORAGE_PROBE_IMAGE` on the daemon, mounts the configured `DOCKER_HOST_STORAGE_PATH` (or DockerRootDir) read-only, and executes a fixed `statvfs` probe with networking disabled and all Linux capabilities dropped. Unqualified helper-image references follow `DOCKER_MIRROR` and are pulled on demand when absent from the daemon.

The helper runs as root only **inside that short-lived isolated container** because DockerRootDir is commonly not searchable by arbitrary non-root UIDs. It is not privileged, has no writable host mount, and does not share the host PID or network namespace. If a daemon/user-namespace/MAC policy still blocks the mount, the deployment event includes the original probe exception under `probe_error`; unknown host capacity remains fail-closed rather than silently allocating persistent data without a capacity check.


## Docker storage preflight

Managed local-volume creation checks free capacity on the Docker daemon host, not inside the Django/Celery container. The worker runs the pinned `DOCKER_STORAGE_PROBE_IMAGE` on that daemon, read-only mounts DockerRootDir (or the operator-configured `DOCKER_HOST_STORAGE_PATH`), and executes a fixed `statvfs` probe. Unqualified helper image references follow `DOCKER_MIRROR` and are pulled on demand when missing.

The helper runs as UID 0 **inside the short-lived isolated container** because DockerRootDir is commonly not searchable by an arbitrary non-root UID. It is not a privileged container: all Linux capabilities are dropped, it has no network, a read-only root filesystem, no-new-privileges, and no writable host mount. If user-namespace remapping or host MAC policy still blocks the mount, the deployment event includes the original probe exception under `probe_error`. Unknown capacity remains fail-closed rather than silently creating persistent storage without a verified host-space check.
