# Django application architecture map

Start with the [high-level backend overview](./OVERVIEW.md) for the end-to-end request → service → revision → deployment → runtime flow. This page then maps the individual application boundaries and source-of-truth rules.

This directory is the canonical architectural index for the fifteen first-party Django applications installed by src/config/settings.py. It is more implementation-aware than the system overview in ../architecture.md.

## Canonical application set

| App | Architectural responsibility | Source |
|---|---|---|
| users | Identity, profiles, roles, balance and profile assets | src/users/ |
| auth_users | Authentication protocol, OTP/recovery, devices and sessions | src/auth_users/ |
| services | Durable workload domain and desired executable state | src/services/ |
| plans | Resource, storage, logging and pricing policy envelope | src/plans/ |
| deploy | Deployment records, deploy logs, base-image registry and Swarm metadata | src/deploy/ |
| deployments | Planning, build, runtime, lifecycle, reconciliation | src/deployments/ |
| logs | Runtime service-log ingestion, persistence and retention | src/logs/ |
| app_catalog | Catalog definitions and multi-service installation coordination | src/app_catalog/ |
| agent | Machine control-plane identity, credentials, scopes, API contracts, audit and delegated operations | src/agent/ |
| messenger | Conversations, membership, messages, media and calls | src/messenger/ |
| tickets | Customer support workflow | src/tickets/ |
| custom_emails | Admin-managed email templates and asynchronous delivery | src/custom_emails/ |
| docs | Product documentation content and media | src/docs/ |
| core | Shared settings, cache, protected media and infrastructure helpers | src/core/ |
| cms | Wagtail page/admin integration | src/cms/ |

src/config/, src/static/, src/templates/ and root documentation/ are not first-party Django application boundaries.

## Cross-app interaction map

```text
users
├── auth_users        identity consumed by authentication state
├── services          ownership and actor identity
├── deploy            deployment creator identity
├── messenger         participants and profiles
├── tickets           ticket owners/staff
├── custom_emails     recipients and senders
├── app_catalog       installation owner
└── cms               Wagtail forms/admin

auth_users
├── users             canonical identity
├── core              settings/cache/email infrastructure
└── custom_emails/core.tasks
                       OTP notification plumbing

plans
└── services          Service.plan carries the customer policy envelope

services
├── plans             quota and plan policy
├── users             ownership/actors
├── messenger         group-based ServiceShare targets
├── deploy            Deploy relationship and compatibility projection
├── deployments       planning/execution
├── logs              service-log access and correlation
└── core              settings/cache/shared infrastructure

app_catalog
├── users             installation owner
├── plans             plan validation
├── services          creates child services
├── deploy            child Deploy records
└── deployments       children use the normal deployment pipeline

messenger
├── users             identity/profile
├── services          ServiceShare group target and cleanup
├── core              protected media
└── Channels/Redis/Celery
                     realtime, cache and scheduled delivery

tickets
├── users             identity and staff scope
├── services/deploy   optional support context
├── core              settings/cache
└── Channels          realtime notifications

custom_emails
├── users             recipients/admin actors
├── tickets           rate-limit helper
├── core              Resend proxy configuration
└── Celery             asynchronous delivery

docs
├── auth_users         auth/permission policy
└── core               file serving policy

core
├── auth_users         authentication adapters
├── deploy/deployments system/runtime adapters
└── major apps         shared settings/cache/admin surfaces

cms
├── users              custom Wagtail user forms
└── app-level hooks    Wagtail snippet administration
```

## Authority map

| Concept | Source of truth |
|---|---|
| User identity | users.User |
| Session validity | auth_users.UserSession plus session checks |
| Service desired lifecycle | services.Service.desired_state |
| Current executable service release | services.Service.active_revision |
| Historical deployment attempt | deploy.Deploy |
| Compatibility deploy projection | services.Service.selected_deploy |
| Executable snapshot | services.ServiceRevision |
| Runtime truth | Docker/Swarm observations consumed by deployments |
| Runtime service logs | logs |
| Deployment lifecycle events | deploy.DeployLog |
| Plan policy | plans.Plan plus operator settings |
| Catalog installation coordinator | app_catalog.ApplicationInstance |
| Durable messenger event metadata | messenger.MessengerEvent |
| Product docs | docs.Document |

## Boundary rules

Identity and authentication are separate. users owns what the account is; auth_users owns how credentials and sessions are validated.

services owns desired workload state and revision snapshots. deployments owns execution and runtime orchestration. deploy persists execution/provenance and infrastructure registry state but is not a second runtime engine.

logs and deploy.DeployLog are separate event systems even though both are called logs.

src/docs is product CMS data; root documentation is engineering architecture memory.

## Problem navigation

| Problem | Start here | Then inspect |
|---|---|---|
| Login/session failure | auth_users/README.md | users, authentication/session tests |
| Resource access leak | resource app API docs | users/share permissions/serializer |
| Service field accepted but runtime ignores it | services/README.md | deployments/execution/02-request-to-plan.md and revisioning |
| Wrong deployment activation | deploy/README.md | deployments/execution/03-execution-lifecycle.md and services/revisioning |
| Unexpected base-image rebuild | deploy/README.md | deployments/execution/08-base-images.md |
| Missing runtime logs | logs/README.md | services runtime-log API and collector |
| Missing deployment logs | deploy/README.md | deployments/execution/09-logs-health-rollback-cleanup.md |
| Secret masking failure | app serializers.md | permission helper and sensitive model |
| Messenger realtime mismatch | messenger/README.md | messenger/background.md |
| Catalog installation stuck | app_catalog/README.md | coordinator tasks and child Deploy |
| Ticket visibility bug | tickets/README.md | permissions, queryset and serializers |

## Reading order

Read ../architecture.md, then this map, then the relevant app README. For deployment work also read ../deployments/README.md before opening src/deployments/.

## Implementation versus intent

Current implementation: domain-specific legacy API aliases, historical-data projections such as `Service.selected_deploy`, migration cleanup paths and deliberate cross-app helpers remain where the owning source/API contract documents them.

Architectural rule: domain state stays with its owning app while execution/runtime coordination is centralized under deployments. Managed tenant workloads use the native Swarm lifecycle; the legacy Deploy facade and standalone non-Swarm runtime have been removed.

Do not assume: a historical field, route alias or cleanup routine implies that a legacy workload runtime is still supported. Package names alone do not prove which production path owns an operation.


## Source-evidence dependency types

| Edge | Evidence mechanism | Current example |
|---|---|---|
| Model relationship | Django FK/O2O/M2M | services.Service.plan -> plans.Plan |
| Python import | Direct cross-app import | auth_users -> users.User; services -> Messenger membership |
| Service invocation | Domain function call across apps | deployment/control -> services.revisioning |
| Task dependency | Celery task owned by another app | app_catalog -> child Deploy; services -> deployments |
| Event dependency | Durable/realtime event crossing boundary | Messenger membership -> ServiceShare cleanup |
| Authorization dependency | Permission calculation reads another app | Service group shares -> Messenger membership; sessions -> UserSession |
| Runtime dependency | Runtime owner differs from persistence owner | deploy -> deployments runtime |

A conceptual product relationship is not an implementation dependency unless one of these mechanisms exists.

## Contract navigation

Service runtime field: services/models.md -> services/state-contracts.md -> services.revisioning -> deployments/execution/02-request-to-plan.md.

Deployment activation race: deploy/state-contracts.md -> deployments/execution/03-execution-lifecycle.md -> deployments/execution/06-workers-concurrency-and-state.md.

Messenger join-request bug: messenger/api.md -> messenger/state-contracts.md -> src/messenger/api/groups.py -> src/messenger/consumers.py.

Session/security issue: auth_users/api.md -> auth_users/models.md -> src/auth_users/session_auth.py and token_serializers.py -> users.
