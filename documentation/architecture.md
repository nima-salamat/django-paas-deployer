# Architecture

PassDeployer is a service-centric Django PaaS whose customer workload execution uses Docker Swarm in the normal runtime path.

## Cross-app architecture

Start with [apps/README.md](apps/README.md) for the canonical Django application graph. The main ownership split is:

~~~text
users             -> canonical identity
auth_users        -> credential/session/authentication state
plans             -> customer resource/logging policy
services          -> durable Service intent + immutable revisions
deploy            -> Deploy provenance + deployment/base-image/operator records
deployments       -> build/planning/runtime/lifecycle/reconciliation execution
logs              -> runtime/service log persistence and ingestion
app_catalog       -> catalog interpretation + multi-Service installation coordinator
agent              -> machine control-plane authentication/scopes/API/audit
messenger         -> messaging/realtime domain
tickets           -> support workflow
custom_emails     -> email template/delivery domain
docs              -> product documentation content
core              -> shared infrastructure/settings/cache/media
cms               -> Wagtail integration
~~~

## Control-plane path

```mermaid
flowchart LR
    Client[HTTP / Agent / Ready App] --> API[Django / DRF / Channels]
    API --> Domain[Owning domain app]
    Domain --> Queue[Celery / background work]
    Queue --> Deploy[Deployments engine]
    Deploy --> Runtime[Docker Engine / Swarm]
    Runtime --> Obs[Observation / logs / events]
    Obs --> State[Durable state]
    State --> Reconcile[Reconciliation]
    Reconcile --> Deploy
```


~~~text
HTTP / WebSocket
 -> Django / DRF / Channels
 -> owning application domain
 -> Celery for asynchronous work
 -> deployments for runtime work
 -> Docker Engine / Swarm
 -> observations/events
 -> durable domain state / realtime notification
~~~

Domain APIs retain authorization and durable state. They do not become alternate runtime engines.

## Service/deployment ownership

~~~text
Service desired state
 -> ServiceRevision (immutable executable snapshot)
 -> Release (immutable promotable unit)
 -> Deploy (execution attempt)
 -> DeploymentLifecycleExecutor
 -> RuntimeContract
 -> SwarmRuntimeAdapter
 -> SwarmRuntime
 -> readiness
 -> canonical activation
~~~

`Service.active_revision` remains the current executable authority. Release is
immutable release/provenance metadata and Deploy records one execution attempt;
neither replaces the Service revision pointer.

Each deployment persists the Service lifecycle generation and active revision
that it observed when queued. Activation compares both values under locked
Service/Deploy rows, so an older Start or a competing promotion cannot win by
finishing later. Direct release selection only repairs the legacy selection
projection for the revision already active; runtime changes go through deploy
or rollback.

Service deletion shares the lifecycle lock with runtime workers. Pre-delete
cleanup holds a PostgreSQL transaction advisory lock through database commit,
bumps the lifecycle generation to `deleted`, and removes only owned resources.
A busy Service cannot be deleted while a worker still owns its session lock.

All managed application and database workloads execute as Docker Swarm
services. The semantic execution path is
`DeploymentPlan -> DeploymentLifecycleExecutor -> RuntimeContract ->
SwarmRuntimeAdapter -> SwarmRuntime`. The removed standalone Docker deploy
facade and compatibility bridge are not available. Docker Engine remains the
build API for immutable images; it is not an alternate workload runtime.


## Runtime truth versus desired state

The database stores desired state/provenance. Docker/Swarm observations describe what actually exists. Reconciliation compares the two and fails closed when runtime identity is unknown rather than silently adopting it.

## Storage

Docker local volumes are node-local. Managed local-volume workloads may be pinned to the volume owner node; this does not provide shared-storage HA.

## Logging split

Runtime service logs are owned by logs. Deployment lifecycle events are DeployLog records in the separate deployment-log database.

## Wagtail

Wagtail is an administration/presentation layer. Domain apps retain ownership and permission rules. Runtime-authoritative fields should remain controlled by domain workflows.

## Runtime prerequisite

An active Docker Swarm manager is mandatory for managed workload operations.
The Compose wrapper fails closed when Swarm is inactive or when a required
external network is still a local bridge. See [installation](installation.md)
for the pre-upgrade migration boundary.
