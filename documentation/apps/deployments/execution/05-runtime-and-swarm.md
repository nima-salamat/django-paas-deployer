# 05 — Runtime and Swarm

## Purpose

Separate the semantic runtime contract from the concrete Docker Swarm implementation used by the production lifecycle.

The key rule is:

> Planning describes what should run. Runtime makes infrastructure do it. Observation reports what actually happened.

## Runtime layers

```text
DeploymentPlan
      |
      v
RuntimeSelection
      |
      v
RuntimeContract
      |
      v
SwarmRuntimeAdapter
      |
      v
core.swarm.SwarmRuntime
      |
      v
Docker Engine / Swarm
```

`core.swarm.SwarmRuntime` remains the stable runtime facade. Its
configuration-to-service-spec boundary lives in `core.swarm_compiler`: that
module validates replica and placement inputs, translates the execution
contract, and compiles labels, networks, resources, health checks, and ports.
The facade re-exports the compiler entrypoints so existing callers and tests
continue to use `deployments.core.swarm.compile_compose_service`.

`SwarmRuntime` composes focused collaborators under `core/swarm_components/`:

| Collaborator | Responsibility |
|---|---|
| `task_inspector.py` | Convert Docker service/task observations into the stable state records. |
| `readiness.py` | Enforce the existing readiness, cancellation, image, and runtime-contract checks. |
| `diagnostics.py` | Collect task/container and persisted log evidence and classify startup failures. |
| `image_operations.py` | Publish multi-node images, validate executable artifacts, and pin local volumes safely. |
| `service_manager.py` | Translate service specs to Docker SDK arguments and create/update ordinary or external-image services. |
| `processes.py` | Apply each enabled process in a runtime graph and record the mutation recovery journal. |
| `lifecycle.py` | Scale, roll back, stop, drain, restart, and inspect service groups. |
| `networking.py` | Provision owned overlay networks and repair public routes using explicit facade callbacks. |
| `cleanup.py` | Enforce ownership checks while removing services and task containers. |
| `statistics.py` | Calculate CPU and memory observations from Docker stats samples. |

The facade keeps the existing method signatures and lazily creates collaborators
from its Docker client. That also preserves lightweight test adapters that
construct a runtime without calling its initializer. Readiness receives the
inspection, diagnostics, and clock callbacks explicitly; the lifecycle owner
and its cancellation decisions remain in the caller.

Service creation/update, lifecycle, and cleanup collaborators use explicit
runtime callbacks for the small operations they coordinate. The process
orchestrator owns the multi-service apply workflow and its recovery journal;
`SwarmRuntime.apply_processes()` remains the stable facade entry point.

## RuntimeSelection

**Path:** `runtime/registry.py`, `runtime/contract.py`

### Called by

`DeployService._compile_native_plan()` and `DeploymentLifecycleExecutor`.

### Inputs

Operator policy, cluster metadata, optional capability requirements.

### Output

RuntimeSelection.

### Why backend selection is separate

A Service request may specify application behavior, but it must not select arbitrary host infrastructure.

The registry intentionally ignores `backend` fields on Service/Revision/Deploy tenant data.

### Availability

With `probe=False`, selection can remain UNKNOWN availability.

With `probe=True`, the adapter checks whether the runtime is active, reachable and manager-capable.

Do not interpret UNKNOWN as ACTIVE.

## Mandatory runtime

Docker Swarm is the only supported managed-workload backend. The registry
returns the Swarm runtime and rejects stale operator policy that explicitly
requests a different backend. There is no `LEGACY_DOCKER` enum value and no
`SWARM_ENABLED` opt-out. If the manager is inactive or unavailable, runtime
operations fail closed; they do not fall back to standalone Docker containers.

Docker Engine remains part of the build pipeline (image creation and build
cache handling) and may be used for ownership-verified migration cleanup. Those
operations do not constitute a second workload runtime.

## RuntimeCapabilities

**Path:** `runtime/capabilities.py`

Capabilities describe what a backend supports:

- service scheduling;
- replicas;
- rolling update;
- rollback;
- node constraints;
- overlay networks;
- persistent volumes;
- service logs;
- health checks;
- process graph.

### Why capabilities exist

The plan compiler can reject impossible requests before making runtime changes.

## RuntimeAvailability

Availability describes:

- enabled/disabled;
- reachable/unreachable;
- manager-capable/degraded;
- reason code.

### Why separate it from capabilities

“Backend cannot do this” and “backend could do this but Docker is currently unavailable” have different recovery behavior.

## Runtime Execution Contract

Path: `runtime/execution_contract.py`

The Runtime Execution Contract is the canonical executable semantics carried
from the immutable revision graph into the concrete runtime adapter.

Runtime environment values and secrets follow a related but separate rule. `ServiceRuntimeGraph.runtime_environment` is built from the redacted revision environment snapshot and must not contain secret plaintext. `materialize_revision_config(revision)` resolves the revision's exact versioned secret references at the deployment boundary. The native Swarm path merges back only `env.*` references whose scope is `runtime` or `both`; it must not replace those resolved values with the non-secret graph map, nor forward build-only or unreferenced secrets. This preserves revision-pinned credentials without storing them in the graph snapshot.

It records only non-secret execution intent:

- `entrypoint_source`: `IMAGE`, `PLATFORM` or `USER`;
- image-level `Entrypoint` and `Cmd`;
- final Swarm `Command` and `Args`;
- catalog/image ownership flags;
- process name and contract version;
- required absolute executable paths that can be checked before startup.

### Docker ENTRYPOINT ownership

For an image-owned ENTRYPOINT:

```text
ContainerSpec.Command = None
ContainerSpec.Args    = effective application arguments
```

A compatibility `entry_point` must never become `/bin/sh -lc ...`
when the immutable image owns ENTRYPOINT.

For a user/platform-owned entrypoint, `Command` represents the effective
entrypoint and `Args` represents the command arguments. This preserves the
Docker distinction between entrypoint and command instead of flattening both
into one shell string.

### Contract boundaries

The same contract is compared at:

```text
Revision snapshot
    -> Runtime Graph
    -> Deployment Plan
    -> Swarm compile
    -> Docker/Swarm service ContainerSpec
    -> failed task/container observation
```

Each boundary may carry a deterministic non-secret fingerprint:
`revision_contract_hash`, `plan_contract_hash`,
and `compiled_swarm_contract_hash`. When they disagree, diagnostics should
name the first boundary where the drift became observable.

### Provenance

Runtime diagnostics retain deployment, service, revision, release and process
identity plus worker provenance such as the deployed code/build SHA,
worker start time and worker instance identifier. Current repository HEAD is
not sufficient evidence for a long-lived Celery worker.

## RuntimeContract

Path: runtime/contract.py

This is the semantic interface for a runtime backend.

### apply(plan, operation_key, cancel_check)

The input is a native DeploymentPlan. The adapter must not require
DeploymentConfig.

The operation key is part of the backend mutation boundary, and cancellation
is passed into the runtime operation instead of being checked only by the
caller before entering a blocking call.

### inspect(identity)

Returns observed runtime state and never invents desired state.

### wait_ready(handle, timeout, cancel_check)

Readiness is an interruptible polling operation. Swarm checks cancellation
inside the polling loop and preserves the distinction between cancellation,
timeout and runtime failure.

### stop(handle) / remove(handle)

Perform explicit mutations against the identified managed resource.

### rollback(plan, operation_key, target_plan, cancel_check)

Rollback requires an explicit known-good target. The target plan carries the
historical immutable artifact reference; rollback does not rebuild source.

## RuntimeHandle

A handle carries:

- backend;
- RuntimeIdentity;
- runtime id;
- resource name;
- metadata.

### Why a handle exists

Later lifecycle operations must act on the resource returned by apply rather than rediscovering an arbitrary same-name resource.

## RuntimeObservation

**Path:** `runtime/observations.py`

### Status semantics

- MISSING: no managed runtime found;
- PROVISIONING: exists but not ready;
- READY: backend-level ready;
- STOPPED: intentionally not running;
- DEGRADED: exists but not fully healthy/ready;
- FAILED: runtime reports failure;
- UNKNOWN: insufficient observation.

### Ownership warning

An observation can tell you what exists, but identity fields determine whether it is yours.

## SwarmRuntimeAdapter

**Path:** `runtime/swarm/adapter.py`

### Why it exists

It is the runtime boundary between the runtime-neutral execution contract and the concrete Swarm implementation.

### Called by

RuntimeRegistry and runtime contract tests.

### Preconditions

SwarmRuntime must be available and the native DeploymentPlan must contain the runtime identity and artifact/image reference required by the adapter.

### Output

RuntimeOperationResult + normalized RuntimeObservation/RuntimeHandle.

### Important behavior

Inspection does **not** automatically invent a revision id. If a managed revision label is absent, the observation retains unknown revision identity so reconciliation can fail closed.

### Must not do

Do not make this adapter a second independent Swarm implementation.

## Current concrete implementation: core/swarm.py

**Path:** `core/swarm.py`

The production Swarm application path reaches this class through `DeploymentLifecycleExecutor` and `RuntimeContract`.

### It owns

- Docker Engine API interactions;
- Swarm service create/update/remove/stop;
- task inspection;
- image publication;
- network attachment;
- volume placement validation;
- healthcheck conversion;
- process-to-service mapping;
- service labels;
- runtime readiness.

### It consumes

A native DeploymentPlan with normalized process specifications. A transient DeploymentConfig may still be used by the build/Dockerfile subsystem, but it is not the runtime contract.

It should not derive tenant security policy from raw request data.

## Process-to-Swarm-Service mapping

`SwarmRuntime.apply_processes()` maps each enabled process to an independent Swarm Service.

- `web` uses the canonical service runtime name;
- other process names receive service-name suffixes.

If the graph has no process list, a default web process is synthesized.

### Replica invariant

Each enabled process may run from 1 through 8 replicas. The runtime and revision validator share the same upper bound.

## Network behavior

Runtime network semantics are based on EndpointSpec/NetworkSpec.

Public HTTP/HTTPS/WebSocket endpoints can produce Traefik labels and require proxy network integration.

The runtime, not the platform plugin, owns actual Docker network creation/attachment.

## Volume behavior

Persistent volumes are registry-backed.

`VolumeMountManager`:

- validates names and bind sources;
- rejects unregistered managed volumes;
- preserves size/accounting metadata;
- prevents accidental same-name local-volume creation when a required volume is missing on the connected node.

Swarm local-volume pinning can add a node.id constraint matching the local volume owner.

### Why

Docker local volumes are node-local. Allowing Swarm to recreate a same-named local volume on another node can silently create an empty data store.

## Placement

Placement constraints are intentionally validated.

Supported expressions cover node id/hostname/role/platform and labels. Arbitrary Docker constraint expressions are not a tenant contract.

## Images and distribution

The application image is built before runtime application.

When a Swarm image registry is configured, the runtime may publish the image to the configured registry namespace for multi-node pulls.

Runtime does not rebuild the application image.

## Readiness

Swarm readiness is a state machine, not a fixed timeout.

Before waiting on task health, the runtime checks for:

- service image drift or rollback;
- failed/rejected/terminal tasks with no replacement;
- observed ContainerSpec drift from the Runtime Execution Contract;
- container exit/error diagnostics;
- configured healthcheck failure.

Deterministic failures should terminate immediately with a structured runtime
error. `SWARM_START_TIMEOUT` is reserved for cases where the evidence still
shows an active/provisioning runtime and no stronger failure can be established.

An observed `exit_code=127` plus a shell `not found` message is reported as
an application-process startup failure when the observed Swarm contract is
valid. The diagnostic explicitly states that this evidence alone does not
prove whether the artifact filesystem or its interpreter is missing.

An observed `exit_code=137` is reported as exit status 137, commonly
associated with SIGKILL but not conclusive proof of the signal. It is classified
as an OOM kill only when Docker's container inspection explicitly reports
`OOMKilled=true`. Otherwise the diagnostic says that OOM is unconfirmed and
includes the exact task's container inspection and task-scoped logs; service
logs are only a fallback because they may contain output from older tasks.

When the service has an automatic `on-failure`/ `any` restart policy and
still desires replicas, readiness continues observing Swarm replacement
scheduling until the overall readiness deadline. A fixed short grace period
must not mark the deployment failed before a slower replacement becomes
ready. Historical failures must not override a newer desired task that is
still pending or running. If no replacement becomes ready before the deadline,
only the newest failed task is eligible for exit-code classification; its
exit/inspection diagnostics are reported.


This is backend readiness, not necessarily application HTTP readiness.

## Health and application readiness

The production readiness check is implemented by `SwarmRuntimeAdapter.wait_ready()` against the Swarm service/task observation:

- The desired replica count must be non-zero and match the number of running tasks.
- If the compiled Swarm `ContainerSpec` contains a Docker HEALTHCHECK, each desired replica must report `healthy`; a merely running task is not sufficient.
- A process-level healthcheck is normalized and compiled into the Swarm service task specification by `core/swarm_compiler.py`.
- An endpoint's `healthcheck_path`, when present, is also translated into Traefik load-balancer healthcheck labels. This routing check is distinct from the lifecycle's Swarm task-readiness observation.

Without a configured Docker HEALTHCHECK, readiness is based on the desired/running task invariant. The standalone `DockerHealthChecker` helper is not the active DeployService/RuntimeContract readiness implementation.

## Labels and identity

Managed runtime labels carry service/deployment/process identity and routing information.

Reconciliation and stale-worker recovery use these labels as positive evidence of ownership.

A same-name resource without the expected identity is ambiguous.

## Historical standalone-resource cleanup

There is no `LEGACY_DOCKER` backend, `SWARM_ENABLED=false` execution mode, or standalone-container fallback. Managed tenant workloads use Docker Swarm only.

Older standalone containers or bridge networks may still exist from installations created by earlier releases. They are migration/cleanup inputs only: the deployment runtime does not start, reconcile, or monitor them. Removal must use the separately scoped ownership checks and preserve any resource whose owner cannot be established.

The old Docker Engine event consumer and its legacy Compose profile are not part of current runtime-log collection; see [runtime log transport](12-runtime-log-transport.md).

## Failure diagnostics

The deployment event/log sink should surface concise fields such as:

```text
error_code
failure_domain
retryability
certainty
boundary
first_detected_boundary
expected_command
expected_args
actual_command
actual_args
revision_id
release_id
worker_code_revision
```

Large task/container inspections remain structured diagnostic details rather
than being flattened into every worker log line. Operators should identify the
first failing boundary before inspecting lower-level Docker logs.

## How to use this layer

Use the runtime contract when implementing backend-neutral lifecycle behavior.

Use `core/swarm.py` when fixing the concrete Docker/Swarm backend behavior.

Use the adapter when changing the runtime-neutral-to-Swarm boundary.

Do not introduce a Docker call in planning simply because the runtime object is not convenient to reach.

## Related code

- `src/deployments/runtime/contract.py`
- `src/deployments/runtime/capabilities.py`
- `src/deployments/runtime/observations.py`
- `src/deployments/runtime/registry.py`
- `src/deployments/runtime/swarm/adapter.py`
- `src/deployments/core/swarm.py`
- `src/deployments/core/volumes.py`
- `src/deployments/core/manager/`
