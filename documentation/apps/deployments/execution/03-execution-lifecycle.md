# 03 — Execution lifecycle

## Purpose

This is the operational map of one application deployment. Read it before
changing execution, activation, cancellation, rollback or runtime behavior.

## Production call chain

~~~text
deploy()
  |
  v
DeployService.execute()
  |
  +--> PostgreSQL advisory lock
  +--> StateManager ownership/fencing
  |
  v
ensure_revision_for_deploy()
  |
  v
_process_deployment()
  |
  +--> revision snapshot + normalized configuration
  +--> platform detection + policy validation
  |
  v
native DeploymentPlan
  |
  v
DeploymentLifecycleExecutor
  |
  +--> strategy.plan()
  |      +--> base-image resolution
  |      +--> Dockerfile generation
  |      +--> application artifact build
  |      +--> immutable BuildArtifact
  |      +--> immutable Release
  |
  +--> RuntimeContract.apply()
  +--> RuntimeContract.wait_ready()
  +--> canonical activation / success
  |
  v
DjangoDeploymentState.finish()
  |
  v
terminal Deploy + durable event
~~~

The native Swarm path never constructs DeploymentOrchestrator. The lifecycle
executor is the production lifecycle owner.

The build step still uses the existing Dockerfile generator and image manager,
but the resulting artifact is promoted into a durable BuildArtifact before
runtime application.

## Activation, cancellation and resource ownership

Every queued Deploy stores the Service lifecycle generation and active
revision it observed. Native Swarm and database Deploy activation may replace
the active revision only when both captured values still match under the
Service/Deploy row locks. A cancellation observed at the activation boundary
is committed as terminal cancellation and runs ownership-fenced cleanup.

The resource journal advances through `planned`, `created`, `ready`, and
`active`. Failure and cancellation record `retired` or `cleanup_pending` before
the Deploy terminal transition. A post-activation cleanup failure leaves the
Deploy succeeded, records cleanup/reconciliation state, and does not roll back
the authoritative revision. A rollback is reported as successful only after
the previous runtime handle is identified and readiness is confirmed.

## Entry: Celery task

**Module:** `deployments/celery/tasks.py::deploy`

### Preconditions

- Deploy id exists;
- task is not already cancelled;
- database platform guard has either routed DB work or determined application path.
- the Deploy carries the lifecycle generation and active revision observed when
  that execution intent was queued.

### Action

Calls `DeployService.execute()` with the Celery task id as execution owner.

### Retry boundary

Permanent errors are logged without retry. Only `DeploymentError` instances carrying recoverable=True are retried. Unknown Python errors are translated to non-recoverable platform errors.

### Why the task boundary matters

Celery is where asynchronous retry/acknowledgement semantics belong. It should not become a second deployment state machine.

## DeployService.execute()

**Module:** `celery/services/deploy_service.py`

### Called by

Application Celery deploy task and recovery requeue.

### Preconditions

Deploy exists and has a Service.

### Action

1. obtains Service id;
2. acquires per-Service PostgreSQL advisory lock;
3. enters `_execute_locked()`.

### Why advisory lock exists

Image builds and Docker runtime operations outlive a transaction. A row lock released before those operations would allow a second deployment to start against the same Service.

### Postcondition

Either the lifecycle has been completed by the owner or execution was skipped/failed under the ownership contract.

## State start

**Module:** `core/state/manager.py`, `celery/service_status.py`

### Preconditions

Service is in the expected queued/eligible state and task ownership matches.

### Transition

```text
Service  QUEUED -> DEPLOYING
Deploy   PENDING -> RUNNING
```

### Side effect

The Deploy receives task ownership and heartbeat timestamps.

### Why

This is the authoritative handoff from async queue delivery to active deployment execution.

Database deployments acquire the same Service advisory lock before claiming
the Deploy and Service rows. They keep it for the full database runtime
operation, so row ownership is never established before the long-lived
per-Service lock.

## Revision boundary

`ensure_revision_for_deploy()` is called before the deployment uses mutable configuration as an execution source.

### Postcondition

`deploy_item.revision_id` exists and can materialize the executable snapshot.

If revision creation fails, no runtime execution should continue.

## _process_deployment()

This is the Django application composition layer. It materializes the
revision-derived configuration and enters the single native Swarm lifecycle.

It:

1. materializes revision config;
2. normalizes profile/config;
3. uses Service Plan platform as the execution-family authority;
4. refines supported framework aliases;
5. validates scoped customizations;
6. resolves the Dockerfile/build inputs;
7. runs `DeploymentValidator.validate_for_deploy()`;
8. compiles the immutable `DeploymentPlan`;
9. invokes `_execute_native_swarm_lifecycle()` and
   `DeploymentLifecycleExecutor`.

There is no standalone-container restart shortcut or non-Swarm fallback. If
the native plan cannot be compiled, the deployment fails before runtime
mutation rather than falling back to a second executor.

### Runtime apply and recovery

The lifecycle executor applies the native plan through
`RuntimeContract` / `SwarmRuntimeAdapter`. Desired-state changes,
readiness, activation, cancellation and rollback are all expressed against
Swarm services and their owned task generations.

The lower-level `DeploymentOrchestrator` is retained as a Swarm-only build and
runtime helper for focused integration/recovery coverage. It no longer accepts
a runtime backend selector or creates, renames, starts or reconciles
standalone containers. Production DeployService execution uses the native
lifecycle executor described above.

### Important ownership rule

The deployment constructs the immutable plan once and passes it explicitly.
The transient `DeploymentConfig` is confined to Dockerfile/build rendering;
downstream runtime code must not reparse mutable `Deploy.config` to discover a
different policy.

## Base-image phase

The orchestrator calls `ensure_base_images()`.

### Preconditions

The platform/runtime version is known enough to derive BaseImageSpec.

### Output

Usable base image refs, potentially after cache reuse or dedicated worker build.

### Timing contract

The base-image wait has a separate phase deadline. When it becomes ready, application deployment receives a fresh application budget.

## Application image

After base-image resolution, the orchestrator renders/builds the deployment-specific application image.

### Important distinction

A successful application image is not yet a successful deployment.

No Service activation should happen until runtime readiness succeeds.

## Runtime application

### Swarm mode

The native Swarm branch no longer enters this orchestrator. `_execute_native_swarm_lifecycle()` uses `DeploymentLifecycleExecutor` -> `RuntimeContract` -> `SwarmRuntimeAdapter` -> `SwarmRuntime`.

### Runtime handle contract

A successful runtime apply must return a `RuntimeHandle`. The handle is the stable identity used by readiness, cancellation cleanup and rollback. If apply reports success without a handle, lifecycle execution fails before readiness or activation with `runtime_handle_missing`.

This prevents the lifecycle from guessing which external resource it owns from a name or from mutable service state.

### Runtime mode

There is no standalone-container deployment mode or non-Swarm fallback. Managed application and database workloads are applied as Swarm services; the production lifecycle enters them through `DeploymentLifecycleExecutor` and `RuntimeContract`.

### Why runtime is late

The application image/build decisions are complete before external runtime mutation. This reduces the window in which a failed build can disturb the currently active workload.

## Readiness

Readiness occurs after runtime application.

### Swarm

Current Swarm readiness is satisfied by the runtime service reaching one running task per enabled process.

### Application health within Swarm readiness

The Swarm adapter waits for the desired service/task state. Where the immutable execution plan includes an application healthcheck, the healthcheck is compiled into the Swarm task specification and participates in the service's task readiness/replacement behavior.

The old `DockerHealthChecker` helper is not the active production readiness path.

### Postcondition

Only a successful readiness result is allowed to enter activation.

## Activation

**Caller:** the callback created in `DeployService._execute_locked()`.

### Preconditions

- runtime readiness succeeded;
- worker still owns execution;
- Service row can be locked.

### Algorithm

1. lock Service and Deploy;
2. verify execution owner, cancellation state, captured lifecycle generation,
   captured active revision, and the previous deployment;
3. return a typed outcome (`activated`, `cancelled`, `conflict`, or `stale`)
   when the compare-and-set does not activate;
4. call `activate_revision_locked()` only if the complete intent still matches;
5. set desired_state=running in the same transaction.

### Why compare previous_deploy_id

Without the compare-and-lock, deployment A could start first, deployment B or a
stop/cancel operation could change the Service later, and A could overwrite the
newer intent after a long build. The queued generation and active-revision
snapshot make that stale completion detectable.

### Postcondition

Service.active_revision points to the newly activated revision and selected_deploy is updated only as a compatibility projection.

## Resource journal and post-activation finalization

Before applying runtime resources, lifecycle execution records the planned
resource identities in the recovery journal. Apply, readiness, activation,
retirement, and failed cleanup update that journal so recovery can identify
what the deployment owns even if the worker disappears between Docker calls.
After activation, finalization failures are persisted as reconciliation work;
they do not silently roll back an already-authoritative revision.

Force cancellation increments the Service lifecycle generation immediately,
revokes the task without terminating a worker that may still be in an external
call, and queues ownership-checked cleanup. Cleanup uses journaled identities
and runtime ownership labels, and preserves the active revision's resources.

## Cleanup

Cleanup starts after activation for destructive “remove old release” operations.

### Safe invariant

Before activation, a failed deployment must not remove the only known-good previous release.

### Global Docker cleanup

Not owned by an individual deployment. `CleanupManager.prune_dangling_images()` intentionally performs no global prune.

## State finalization

**Module:** `deploy/deployment_state.py::DjangoDeploymentState`

### Called by

DeployService after orchestrator result and in exception paths.

### Preconditions

The worker computes a result and current ownership can be checked.

### Postcondition

Owned terminal transitions are committed through `StateManager.transition_deploy_terminal_if_owned()`.

A stale worker cannot overwrite a newer terminal outcome.

When a failed attempt restores the previously active revision and its readiness
check succeeds, the Service projection is returned to RUNNING only if a
transaction still sees the same lifecycle generation, active revision, and
desired running state. The failed Deploy remains failed, keeping attempt
outcome separate from the restored Service state.

## State machine: meaning and allowed flow

| State | Meaning | Who enters | Expected next | Must not happen |
|---|---|---|---|---|
| PENDING | queued but not executing | request/re-execution | RUNNING, CANCELLED, FAILED | runtime mutation without owner |
| RUNNING | this worker is executing | task start | SUCCEEDED, FAILED, CANCELLED, ROLLING_BACK | assume runtime is already healthy |
| ROLLING_BACK | restoring previous release | failure recovery | ROLLED_BACK or FAILED | declare success before restore |
| SUCCEEDED | deployment completed/activated | successful lifecycle | PENDING only by explicit re-execution | transition directly to FAILED |
| FAILED | execution failed | failure path | PENDING by explicit retry/re-execution | silently turn into success |
| CANCELLED | operator cancellation won | cancel path | PENDING only by explicit re-execution | resurrect through stale Celery retry |
| ROLLED_BACK | previous release restored | rollback path | PENDING by explicit re-execution | treat as new revision active |

Service state is a separate state machine and is intentionally only aligned by lifecycle code.

## Cancellation

There are two paths.

### Before worker execution

`PENDING -> CANCELLED` can be committed immediately.

### During execution

```
cancel_requested = true
       |
       v
worker observes at safe boundary
       |
       v
DeploymentCancelled
       |
       v
owned runtime stop/remove where safe
       |
       v
CANCELLED
```

### Race guarantee

The state manager re-checks cancellation under the Deploy row lock. A cancellation committed before completion therefore wins over a late success.

## Rollback semantics

The production rollback contract is Swarm-only. `DeploymentLifecycleExecutor` invokes `RuntimeContract.rollback()` with an explicit, previously known-good `rollback_plan`; the plan identifies the historical immutable artifact and target revision. Rollback is not a rebuild from the current source tree and does not restore a standalone named container.

The lower-level `DeploymentOrchestrator` helper also records Swarm mutations and recovers them through Swarm service rollback/removal. A pre-existing standalone container is never treated as the managed runtime or as an automatic rollback target.

### Failure postconditions

- rollback success -> failure can be reported with rollback performed;
- rollback failure -> failure is preserved and operator intervention may be required;
- no previous release -> rollback cannot restore an older image.

## Interruption

If the worker crashes:

- no later worker may assume its runtime side effects are safe to delete;
- reconciliation must verify external identity before cleanup or recovery;
- a same-name or otherwise historical standalone Docker resource is not evidence that the crashed Swarm deployment succeeded; migration cleanup must first prove resource ownership.

## How to modify the lifecycle safely

Change the first layer that owns the behavior.

Do not:

- add Docker retry policy to Service;
- activate inside runtime code;
- change lifecycle status with a direct assignment;
- let cleanup run before activation without an ownership proof;
- infer success from a same-name running resource.

## Related code

- `src/deployments/celery/tasks.py`
- `src/deployments/celery/services/deploy_service.py`
- `src/deploy/deployment_state.py`
- `src/deployments/core/orchestrator.py`
- `src/deployments/core/state/manager.py`
- `src/deployments/common/state_machine.py`
- `src/services/revisioning.py`


## Ready-to-Deploy entry point

A catalog installation reaches this lifecycle only after `ApplicationInstanceService` has created a normal child `Deploy`. The catalog coordinator owns dependency readiness and dispatch fencing, while this subsystem owns revision compilation, DB/app routing, build/runtime execution, readiness and terminal Deploy state. A catalog database child therefore follows the existing DBDeployer path rather than the APP image-build path.
