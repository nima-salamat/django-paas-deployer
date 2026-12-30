# app_catalog background behavior

start_application_installation claims/continues an ApplicationInstance execution and advances the child-service DAG.

gate_application_service waits for child prerequisites before dispatch. The coordinator never re-resolves the catalog during recovery: its graph comes only from `ApplicationInstance.definition_snapshot._application_orchestration`, while generated credentials remain in ServiceSecret/ServiceSecretVersion.

advance_application_service creates/dispatches the next ApplicationInstanceService child.

application_service_failed records a child failure and prevents unsafe continuation.

cancel_application_installation stops future dispatch and performs safe terminal cleanup.

reconcile_application_installations is the recovery scheduler: it inspects persisted execution_task_id/deadline and child bindings to requeue or fail stale coordinator work. It must not infer a missing child from a transient query result and blindly duplicate it.

`supervise_ready_applications` is the independent runtime supervisor for installations in RUNNING, DEGRADED or STOPPED. It periodically validates the immutable installation graph, private-network ownership, child Deploy terminality, required-child success, Service desired state and successful-child runtime status. It records parent STOPPED when all child services are intentionally stopped, restores RUNNING when all are healthy, and uses DEGRADED when child runtime state is mixed or not running as requested. Recoverable child runtime problems are recorded as `APPLICATION_RUNTIME_DEGRADED` while the normal deployment monitor performs the actual Docker/Swarm repair; structural coordinator corruption fails closed as `APPLICATION_STATE_CORRUPTED`.

Account deletion is coordinated by `users.tasks.finalize_user_deletion`. `ApplicationInstanceService.service` and `ApplicationInstanceService.deploy` use database `RESTRICT`: direct child Service/Deploy deletion remains blocked while bound, while a compound User deletion can remove the complete ApplicationInstance graph together. Child Service cleanup remains the normal ownership boundary.

Queue routing for these tasks is configured centrally in src/config/settings.py. Child deployment work remains subject to deployments ownership/retry/fencing rules.

Tests: `users/tests/test_user_deletion_users.py`, test_application_plan.py, test_adversarial_contracts.py, test_compatibility.py and integration/test_ready_app_runtime.py protect deletion, planning, security and normal runtime integration.

## Management command: migrate_service_domain

Source: src/app_catalog/management/commands/migrate_service_domain.py.

Backfills legacy catalog child Deploy rows into the Service -> ServiceRevision domain without deleting legacy plaintext data. The optional --application UUID limits the operation to one ApplicationInstance. Rows without a Deploy or with an existing revision are skipped; revision materialization errors are reported and make the command exit non-zero.

This is a migration/repair command, not an installation command. It is safe to rerun for already-revisioned children because those rows are skipped.


## Required-service failure cleanup

A failed required child (for example, MariaDB in WordPress) is a parent-application failure, not an isolated child failure. The coordinator records the original failed service and moves the parent into `STOPPING / failure_cleanup`. It fences every child Service with a new lifecycle generation, cancels children that have not started, requests cancellation for in-flight Deploys, then reuses the reverse topological Stop All sequence to stop already-running and partially-created runtimes.

The parent is marked `FAILED` only after every child runtime is confirmed stopped. A Start All failure is finalized as `DEGRADED` after cleanup. A stop failure leaves the parent in the durable `STOPPING / failure_cleanup_failed` state so `reconcile_application_installations` retries it; it is not reported as cleanly failed while a sibling may still be running. The original failure code/message is retained, and database volumes/Service rows are not deleted by this automatic stop operation.

The `stop_failed_application_runtime`, `stop_application_runtime`, `advance_application_stop`, and `application_stop_failed` tasks run on the dedicated `deployments` queue. Legacy installations already marked `FAILED / service_failed` by older releases are adopted by the reconciler and passed through the same cleanup path.
