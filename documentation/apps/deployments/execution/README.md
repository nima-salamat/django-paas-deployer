# Deployments architecture manual

## Read this first

**This file is the canonical entry point for deployment architecture. Read it before opening source under `src/deployments/`.**

The purpose is not to list modules. It is to preserve the reasoning needed to modify the deployment engine safely.

When this manual and implementation disagree, **current master code is authoritative**. Update the manual rather than rationalizing a stale claim.

## What the subsystem does

PassDeployer turns durable Service intent plus an immutable ServiceRevision into runtime infrastructure and then continuously reconciles that infrastructure.

```text
Service / ServiceProcess
        |
        | mutable desired intent
        v
ServiceRevision
        |
        | immutable executable snapshot
        v
Deploy
        |
        | one execution + ownership + provenance
        v
deployments application/planning/build/runtime
        |
        v
Docker Engine / Swarm
        |
        v
Swarm Service / Task
```

The deployment subsystem owns execution, not the business definition of the Service.

### Ownership map

| Concern | Owner | Why |
|---|---|---|
| User/service intent | `src/services/` | It must remain durable and declarative. |
| Immutable executable intent | `services.revisioning` | Deployment must not race mutable Service fields. |
| One execution attempt | `src/deploy/models.py::Deploy` | Provenance, timing, ownership and diagnostics belong to the attempt. |
| Normalized execution description | `deployments/planning/` | Planning needs a runtime-neutral contract before infrastructure calls. |
| Docker/Swarm calls | `deployments/core/` + runtime adapters | Infrastructure state is external and must be isolated from policy. |
| Persisted lifecycle transitions | `deployments/core/state/` + `common/state_machine.py` | State changes need one auditable transition contract. |
| Desired/observed repair choice | `deployments/reconciliation/` and current monitor | Reconciliation must not silently redefine desired state. |
| Async execution | `deployments/celery/` | Long-running work, retries and worker ownership belong at the async boundary. |

## Production architecture

The normal Swarm path is now the single native lifecycle:

~~~text
Celery deploy task
  -> DeployService.execute()
  -> service advisory lock + durable ownership
  -> immutable ServiceRevision
  -> native DeploymentPlan
  -> DeploymentLifecycleExecutor
  -> RuntimeContract
  -> SwarmRuntimeAdapter
  -> SwarmRuntime
  -> readiness
  -> canonical activation + terminalization
~~~

DeployService remains the Django/application integration boundary. The native
lifecycle executor owns the sequencing of planning, runtime application,
readiness, activation and terminal error handling.

The rebuild API view does not instantiate Docker managers. It delegates to
`RebuildRuntimeTeardown`; the concrete Swarm, database and image adapters are
composed by `infrastructure/rebuild_teardown.py`. This keeps Docker binding
outside the HTTP presentation module while preserving the existing teardown
ownership and retry policy.

The compatible coordinator lives in `celery/services/deployment_pipeline.py`.
Its focused stages live under `celery/services/pipeline/`:

- `source_processing.py` resolves the immutable revision and prepares source execution;
- `swarm_deployment.py` assembles the selected revision, runtime graph and plan inputs;
- `native_lifecycle.py` composes the build callback and native lifecycle ports;
- `volumes.py` owns application volume materialization;
- `helpers.py` holds pure deployment identity/configuration transformations.

`DeployService` retains compatible method signatures and delegates to a lazily
created `DeploymentExecutionPipeline`. The stage modules do not own a second
lifecycle: `DeploymentLifecycleExecutor` remains the only owner of
plan/apply/readiness/activation sequencing.

A transient DeploymentConfig may still be created for the Dockerfile generator
and build subsystem. It is not the runtime contract and is never passed to
SwarmRuntimeAdapter.

### Runtime boundary

There is one managed workload backend: Docker Swarm. The legacy `Deploy` facade, plan-to-DTO compatibility compiler and standalone non-Swarm execution path have been removed. The native production lifecycle passes `DeploymentPlan` directly through `DeploymentLifecycleExecutor`, `RuntimeContract` and `SwarmRuntimeAdapter`.

The lower-level `DeploymentOrchestrator` has **not** been deleted: it remains a Swarm-only build/runtime helper for focused integration and recovery coverage. It is not the production DeployService lifecycle owner and has no standalone-container backend selector or fallback.

A transient `DeploymentConfig` remains in parts of Dockerfile/image-build preparation. It is a build DTO, not a runtime backend contract.

The adapter delegates concrete Docker API operations to `core.swarm`. That is an infrastructure boundary, not a second deployment lifecycle.

ReconciliationPlanner remains pure. Scheduled monitoring observes and repairs Swarm services only, preserving fail-closed resource identity rules.

## Dependency direction

The intended semantic direction is:

```text
Service domain / revision
        |
        v
Application deployment boundary
        |
        v
Planning / strategy
        |
        v
Runtime contract
        |
        v
Concrete runtime
        |
        v
Docker / Swarm
```

The concrete runtime adapter delegates to `core/swarm.py`; this is the single
supported infrastructure implementation, not a compatibility exception.

There is a second direction for reconciliation:

```text
Desired state + revision provenance
              |
              v
Runtime observation
              |
              v
Reconciliation decision
              |
              v
Runtime action
```

And the async direction:

```text
Celery task
   -> ownership/state gate
   -> lifecycle/execution
   -> external runtime
   -> terminal state
```

### Boundary rule

A dependency is not justified merely because a symbol is importable.

If you are tempted to make a Docker call from planning, put lifecycle transitions in a platform plugin, or let reconciliation invent configuration, stop and identify the owner first.


## How to use the major packages

### `application/`

Use this package when changing the **semantic lifecycle contract**.

- `DeploymentExecutionContext` carries immutable identity, worker ownership, cancellation and event ports.
- `DeploymentLifecycleExecutor` owns the generic sequence of plan -> apply -> readiness -> activation -> terminal state.
- `DeploymentStrategyResolver` chooses the workload strategy.
- `cancellation.py` contains framework-neutral cancellation policy.

**Called by:** `DeployService._execute_native_swarm_lifecycle()`; the executor owns production lifecycle sequencing for the Swarm runtime.

**Preconditions:** lifecycle composition must already have a RuntimeSelection, strategy, persistence port and ownership/cancellation callbacks.

**Must not:** perform Django ORM work or Docker SDK calls in the framework-neutral application layer.

### `celery/`

Use this package when changing **asynchronous ownership**: queue selection, retry policy, scheduled monitor work, stop/redeploy task boundaries or task-id fencing.

**Called by:** API/service operations, Beat and recovery paths.

**Consumes:** durable IDs plus a Celery task id.

**Produces:** asynchronous invocation of the lower lifecycle/runtime layers.

**Must not:** duplicate the deployment state machine or make queue delivery itself authoritative runtime state.

The source-to-runtime implementation stages live in
`celery/services/deployment_pipeline.py`; keep `DeployService` as the
compatibility/application coordinator and preserve its established signatures.

The scheduled monitor is split by responsibility:

- `celery/schedules.py` retains the decorated Celery task, distributed lease
  acquisition/renewal, worker recovery phases, and stable compatibility exports.
- `celery/monitoring/lease.py` owns the shared context-local lease-loss signal.
  Both the scheduler wrapper and reconciliation functions import the same
  ContextVar; reconciliation must stop before starting another mutation after
  lease loss.
- `celery/monitoring/reconciliation.py` owns desired-state dispatch,
  DeploymentPlan reconstruction from the current promoted Release, runtime
  reconciliation, ownership/generation fencing, and stale base-image recovery.

The old private helper names remain importable from `celery.schedules`. The
reconciliation module does not own Celery task registration or acquire a
second scheduler lease; it receives the active lease context from the
scheduler call chain.


### `common/`

Use common modules for rules that must be shared across multiple deployment paths:

| Module | Use |
|---|---|
| `config.py` | Parse/sanitize Deploy.config and enforce the public config vocabulary |
| `deployment_profile.py` | Normalize legacy flat/nested build/runtime profiles |
| `resource_policy.py` | Resolve server-owned build/runtime resources |
| `security.py` | Validate commands, names and host-path boundaries |
| `retry.py` | Shared bounded retry classification |
| `exceptions.py` | Error categories and recoverability |
| `state_machine.py` | Legal Service/Deploy transitions |

A new rule belongs here only when it is genuinely cross-cutting. Do not move Docker behavior here for convenience.

### `core/`

Use this package when fixing the **current concrete execution implementation**.

Start at:

- `orchestrator.py` for the end-to-end concrete pipeline;
- `swarm.py` for actual Swarm API behavior;
- `manager/` for Docker client/image/network/volume/container operations;
- `platforms/` for source/framework interpretation;
- `state/` for locking and lifecycle persistence;
- `health.py`, `rollback.py`, `cleanup.py` for safety-sensitive execution stages.

This package contains concrete Docker/Swarm infrastructure. Before extracting or moving a component, inspect its current caller in `DeployService` and the RuntimeContract adapter.

### `planning/`

Use this package for deterministic conversion of resolved facts into a normalized execution description.

**Precondition:** values should already be represented as bounded configuration/runtime inputs.

**Output:** `ResolvedConfiguration`, provenance and `DeploymentPlan`.

**Must not:** call Docker or mutate lifecycle state.

### `reconciliation/`

Use this package when the question is:

> “Given desired state and observed runtime state, what action should be chosen?”

The planner should return a decision. A runtime executor should perform the actual Docker operation.

### `runtime/`

Use this package when changing backend-neutral runtime semantics: identity, capabilities, availability, handles, observations or backend selection.

Use `runtime/swarm/adapter.py` for the runtime-neutral-to-Swarm boundary. Use `core/swarm.py` for the concrete Swarm implementation.

### `infrastructure/`

Use these adapters when framework-neutral application contracts need Django persistence/runtime composition.

- `django_lifecycle.py` -> LifecycleStore backed by StateManager.
- `django_runtime.py` -> Django loading of operator-managed cluster context and RuntimeRegistry selection.
- `django_cancellation.py` -> cancellation policy applied under the authoritative Deploy row lock.

**Must not:** become a second home for domain policy. Adapters translate between ports and Django state.

### Package interaction rule

When debugging, move **down one architectural layer at a time**:

```text
domain intent
  -> revision
  -> application/lifecycle or DeployService
  -> planning
  -> platform/build
  -> runtime
  -> Docker/Swarm
```

Move back upward only when the lower layer reports a state/concurrency/ownership problem.

Do not skip directly from an API symptom to Docker code without first locating the layer that owns the decision.

## Module map

| Area | Architectural responsibility | Entered from | Produces | Must not own |
|---|---|---|---|---|
| `application/` | framework-neutral lifecycle sequencing, cancellation, strategy ports | future/current lifecycle composition | lifecycle result | Docker details or Django queries |
| `celery/` | task routing, worker boundaries, concrete Django execution | API/monitor/beat | async work + task ownership | business rules that belong to planning/state |
| `common/` | shared parsing, safety, policy, retries, state machine | all layers | normalized inputs/errors/rules | Docker execution |
| `planning/` | configuration resolution, provenance, DeploymentPlan | DeployService / strategy | immutable plan | Docker calls |
| `core/platforms/` | source inspection and framework detection | orchestrator/platform bridge | DetectionResult + ProjectConfig | lifecycle state and Docker |
| `core/` | Swarm-only lower-level build/runtime helper, Docker managers and Swarm runtime | focused integration/recovery helper and monitor | Swarm service/task mutations | production lifecycle sequencing or tenant policy decisions |
| `core/state/` | advisory locks + persisted state transitions | Celery/services/monitor | ownership and state commits | long-running Docker work under row locks |
| `infrastructure/` | Django adapters for ports/contracts | application contracts | persisted state/runtime selection | framework-neutral policy |
| `reconciliation/` | pure desired-vs-observed decision model | monitor/future executor | safe action decision | direct Docker calls |
| `runtime/` | runtime backend contract/selection/observation | application/reconciliation | runtime-neutral handle/observation | tenant policy |
| `runtime/swarm/` | contract adapter around current Swarm implementation | runtime registry | RuntimeOperationResult | second independent Swarm engine |

## End-to-end deployment call chain

The arrows below are semantic contracts, not decoration.

| Transition | Caller | Input | Important effect | Consumer |
|---|---|---|---|---|
| request -> Deploy | service/API layer | requested service state/config | creates PENDING Deploy and queues async work | Celery |
| Celery -> DeployService | `deploy()` | deploy id + Celery task id | establishes async owner | DeployService |
| DeployService -> lock | `execute()` | Service id | serializes all same-Service deployment/stop work | _execute_locked |
| lock -> state start | `StateManager.lock_and_get_deployment()` | Deploy id + task id | Service QUEUED→DEPLOYING; Deploy PENDING→RUNNING | lifecycle |
| state -> revision | `ensure_revision_for_deploy()` | Deploy + Service | freezes executable snapshot | materializer |
| revision -> graph | `ServiceRuntimeGraph.from_revision()` | immutable revision | reconstructs process/runtime semantics | planning/orchestrator |
| graph -> plan | `DeploymentPlanCompiler.compile()` | graph + selection + resolved config | validates capabilities and freezes execution description | native production planning |
| plan -> runtime | `DeploymentLifecycleExecutor` -> `RuntimeContract` -> `SwarmRuntimeAdapter` | native DeploymentPlan + operation/ownership context | applies, waits for readiness, rolls back and reports a runtime handle | production Swarm lifecycle |
| focused helper -> Swarm | `DeploymentOrchestrator.deploy()` | build-oriented DeploymentConfig | builds image and applies only Swarm services/tasks | direct integration/recovery coverage; not the production DeployService lifecycle |
| runtime -> readiness | concrete runtime/health checker | runtime resource | proves resource can serve | activation |
| readiness -> activation | DeployService callback | revision id + previous-deploy expectation | commits active revision under Service lock | Service |
| activation -> cleanup | lifecycle/runtime/resource journal | active replacement + previous resources | removes old owned resources and records cleanup outcome | terminal/reconciliation state |
| cleanup -> terminal | `DjangoDeploymentState.finish()` | result + owner | owned terminal state commit | reconciliation |

## Important lifecycle distinction

Do not confuse:

- **desired state**: what the Service says should run;
- **revision**: immutable executable snapshot;
- **Deploy**: one attempt to make a revision active;
- **runtime observation**: what Docker/Swarm currently reports;
- **worker ownership**: which task may still mutate the attempt;
- **terminal state**: what the database records after lifecycle completion.

A system can be:

- desired running but runtime missing;
- runtime running but desired stopped;
- runtime healthy but not the currently active revision;
- Deploy succeeded but Service state still being reconciled;
- worker stale while a runtime resource exists.

Those are different states and must not be collapsed.

## Architectural rationale

### Why revisioning exists

Service fields are mutable while a build/deploy may take minutes.

Freezing a revision prevents:

- a later Service edit from changing an in-flight deployment's effective configuration;
- rollback from depending on mutable current settings;
- old Deploy rows from being the only reproducibility source;
- activation from mixing one deployment's runtime with another deployment's configuration.

### Why planning exists

Planning separates “what should be executed” from “how Docker happens to represent it”.

That boundary permits:

- capability checks before runtime calls;
- provenance of effective values;
- deterministic contract tests;
- multiple runtime backends without duplicating tenant policy logic.

### Why runtime is separate

Runtime is the infrastructure side of the contract. It should receive resolved intent and translate it into infrastructure.

If runtime starts deciding tenant configuration, Docker API details become a hidden second configuration system.

### Why reconciliation is separate

Reconciliation sees that reality differs from desired state and chooses a repair action. It should not silently change desired state to match whatever happens to be running.

### Why state management is separate

Deployment state changes happen at concurrency boundaries. A state write is therefore more than assigning a string: it must validate the previous state, ownership and cancellation conditions.

## Reading order

1. This README.
2. [01-system-model.md](01-system-model.md) — nouns and ownership.
3. [02-request-to-plan.md](02-request-to-plan.md) — how inputs become a plan.
4. [03-execution-lifecycle.md](03-execution-lifecycle.md) — actual production call path.
5. [04-build-and-platforms.md](04-build-and-platforms.md) — source/build semantics.
6. [05-runtime-and-swarm.md](05-runtime-and-swarm.md) — runtime contract and concrete Swarm.
7. [06-workers-concurrency-and-state.md](06-workers-concurrency-and-state.md) — locks, state, queues, races.
8. [07-reconciliation-and-recovery.md](07-reconciliation-and-recovery.md) — drift and crash recovery.
9. [08-base-images.md](08-base-images.md) — shared runtime image lifecycle.
10. [09-logs-health-rollback-cleanup.md](09-logs-health-rollback-cleanup.md) — diagnostics and destructive boundaries.
11. [10-database-deployments.md](10-database-deployments.md) — specialized branch.
12. [11-testing-contracts-and-invariants.md](11-testing-contracts-and-invariants.md) — executable architecture.
12. [12-build-cache-governance.md](12-build-cache-governance.md) — physical BuildKit governance and tenant application-image retention.
13. Only then open the specific source module.

## Problem-oriented navigation

| Problem | Start here | Then inspect | Why | Primary invariant/test |
|---|---|---|---|---|
| Base image unexpectedly rebuilds | 08-base-images.md | `deploy/base_images.py` | resolver owns compatibility/cache decision | fingerprint/cache tests |
| Deployment stuck RUNNING | 03 + 06 | `deploy_service.py`, monitor | RUNNING is DB state, not proof of runtime health | ownership/state/recovery tests |
| FAILED while runtime is healthy | 03 + 09 | state tracker + event sink + runtime labels | terminal DB state and runtime observation can diverge | activation/reconciliation tests |
| Deployment never activates | 03 | DeployService activation callback + revisioning | activation is fenced and happens after readiness | test_activation_consistency.py |
| Two deployments race | 06 | locks + DeployService | advisory lock spans external work | test_deployment_ownership.py |
| Cancellation races completion | 06 + 03 | cancellation gateway + state manager | cancellation is serialized under the owner fence | test_lifecycle_executor.py |
| Worker disappears | 07 + 06 | monitor + state manager | recovery must prove ownership | recovery/ownership tests |
| Swarm exists but not ready | 05 + 09 | `core/swarm.py`, health | runtime readiness differs from app readiness | test_swarm_runtime.py |
| Wrong framework/platform | 04 + 02 | platform registry/plugin + _process_deployment | detection and policy refinement are separate | multiplatform tests |
| Wrong Dockerfile | 04 | platform bridge + DockerfileGenerator | build inputs were wrong before Docker ran | build regressions |
| Image builds, runtime fails | 05 + 09 | SwarmRuntime/orchestrator | build success does not imply runtime readiness | runtime/readiness tests |
| Persistent volume disappears | 09 + domain storage docs | volume manager + runtime placement | persistence is registered/owned separately | storage/deployment regressions |
| Reconciliation removes wrong resource | 07 | monitor identity checks | same-name is not proof of ownership | recovery tests |
| Docker logs exist but UI does not | 09 | DeploymentLogger + DBAndChannelEventSink | delivery is best-effort and separate from runtime outcome | sink/event tests |
| Database deployment differs | 10 | run_db_deploy + DBDeployer | database path specializes init/readiness | database integration/regression tests |
| Retry occurs unexpectedly | 06 | tasks + common exceptions/retry | retryability is an explicit error property | test_retry.py |
| Retry does not occur | 06 + exceptions | task boundary + error classification | non-recoverable means no automatic retry | retry/failure tests |

## Safe modification rule

Before modifying any deployment component, answer:

1. What architectural owner should own the behavior?
2. Is this desired state, immutable intent, execution state, observed state or worker ownership?
3. What is the caller's precondition?
4. What is the callee's postcondition?
5. Which worker owns the external side effect?
6. What happens if cancellation or ownership loss occurs at that exact line?
7. Which existing test proves the invariant?
8. What must not be bypassed?



## Ready-to-Deploy integration boundary

`app_catalog` supplies installation intent and materialized Services/Deploys; it does not execute them. Catalog DB children use the normal `Deploy` path and are routed by `deployments.celery.tasks.run_db_deploy` to `DBDeployer`. Application-level DAG state is owned by `ApplicationInstance`; child execution state remains owned by `Deploy`.


## Database Celery task handler

The decorated `run_db_deploy` task remains registered in
`celery/tasks.py` with its existing task name, positional arguments, retry
budget, delay, and queue behavior. The worker's database-specific claim,
same-owner retry, cancellation/fencing, DBDeployer execution, event logging,
and terminal state transitions live in
`celery/task_handlers/database.py`.

The old private helper names (`_lock_for_db_deploy`,
`_run_db_deploy_locked`, `_mark_success`, `_mark_failure`, and
`_create_deploy_log`) are imported into `celery/tasks.py` as compatibility
exports. The handler receives the existing Celery Task object, so it uses
the original request ID, retry count, and `self.retry()` policy; it does not
create a replacement task or alter worker ownership.


## Scheduler recovery

Recovery functions are implemented in
`celery/monitoring/recovery.py`: pending cancellation finalization, orphaned
queued-deploy retry, stale worker detection, stale running deployment recovery,
Swarm task/worker repair, and active-deployment runtime reconciliation.
`celery/schedules.py` keeps the Beat/Celery entrypoint, distributed scheduler
lease, and the orchestration order. It re-exports the existing private recovery
helper names for compatibility; the recovery module does not import the
scheduler or acquire a second lease.
