# Prepaid runtime billing


## User-facing usage report

The authenticated owner report is served by `src/services/api/billing_usage.py` at `GET /services/billing/usage/`. The `days` window accepts 1–90 days (default 30); `limit` accepts 1–50 recent ledger rows (default 10). Daily aggregates cover the complete requested window independently of the recent-row limit, and a separate grouping by `service_id_snapshot` feeds the usage page's per-service chart. The recent ledger query is ordered newest-first and capped at 50; `recent_total`, `recent_has_more`, and `recent_limit` support incremental disclosure in the UI.

## Unit and runtime authority

Billing is per PassDeployer `Service`, not per Docker replica. A Service may own its web and worker Swarm services; all processes contribute to one billable session. The hourly Toman rate is read from the Service's current Plan when a session opens and stored on that session so later plan edits do not rewrite historical usage.

Docker Swarm is the runtime authority. Each billing tick obtains one Swarm service inventory, then requests task history only for the Docker Service IDs owned by PassDeployer services. PassDeployer owner labels map Swarm services to a Service UUID. The ownership cross-check includes all paid Services (plus active sessions), not just Services whose desired state is running, so stale desired-state projections cannot hide a live but unlabelled runtime. Task records are grouped in memory by full Docker Service ID.

## Time and rounding

For a new session, the start is the later of the earliest current RUNNING task timestamp, the one-time migration cut-over timestamp, and the Service's last applied observation cursor. This includes the short interval before the next 15-second sweep without retroactively charging existing runtime. Changing a Service's Plan, or changing a Plan's hourly price, advances that cursor for Services without an open billing session. A later free-to-paid change therefore starts charging from the effective change boundary, not from an older Docker task start. An already-open session retains its snapshotted hourly rate until it closes.

For an active session, the next charge uses elapsed microseconds rather than a fixed poll interval:

`cost = hourly_rate × elapsed_microseconds / 3,600,000,000`

The session retains fractional Toman to 12 decimal places. Only the account debit is rounded to 3 decimals, matching the existing balance precision. The residual fraction carries into the next interval. A small negative balance is therefore possible when the final observed runtime interval extends past zero; the amount is not clamped or silently forgiven.

When all tasks are terminal, the newest terminal task timestamp ends the session. A complete inventory that no longer contains an owned Swarm service ends the session at the observation time. Docker API failure, unreadable/conflicting ownership metadata, a task without `ServiceID`, or an unknown task state is an unknown state, not evidence that a container stopped: no session cursor or balance is modified until a complete, attributable inventory can be collected.

## Credit and stop behaviour

Paid services require a strictly positive owner balance at the user API, admin API, deploy-selection API, Ready App child-dispatch gate and again at the actual application/database worker boundary. Plans with a zero or negative hourly rate are free and are not metered.

When the locked owner balance reaches zero or below, billing fences the Service lifecycle with a new generation and requests the existing Celery stop task. The task is idempotent and uses the same service deployment lock as other lifecycle operations. If a stop task is lost or exhausts retries while a task is still running, billing republishes a fenced stop after a 60-second retry window. A newer lifecycle intent is not overwritten, and a deletion intent is preserved.

Receipt credits lock the account row and an already-paid receipt is a no-op, so a top-up cannot overwrite a concurrent debit or apply twice.

## Persistence and efficiency

- `ServiceBillingSession` stores the active interval, rate snapshot, fractional remainder, accumulated charge and stop-dispatch state. A partial unique constraint permits one active session per Service.
- `ServiceBillingTransaction` is the debit ledger with balance before/after, usage interval and an idempotency key. FK deletion does not erase the identity snapshots.
- `Service.billing_last_observed_at` prevents an older overlapping Celery snapshot from reopening a stopped session or moving accounting backwards.
- `ServiceBillingConfig.enabled_at` is populated by the migration and is the cut-over for existing workloads.
- Celery Beat schedules one operations-queue reconciliation every 15 seconds. The collector performs two Docker API inventory calls per tick; database work is processed in bounded batches with row locks and bulk inserts/updates.
- Docker inventory errors leave the last committed cursor untouched. The next tick retries from durable database state.

Build and image-pull time is not billed by this meter; charging begins when a Swarm task actually enters RUNNING. Replica count does not multiply the hourly plan rate.


## All runtime start entry points

Prepaid credit is also checked on declarative `desired_state=running` updates, DeployViewSet rebuild (before teardown), Service revision rollback, immutable Release rollback (both API and worker), Ready App Start All, and monitor-driven Swarm CREATE/UPDATE/REPAIR reconciliation. The app/database deployment workers remain the final guard if credit changes after an API preflight.
