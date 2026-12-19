# Agent API

The `agent` app exposes a stable versioned control-plane API at `/agent/v1/`.

## Architecture

Agent authentication, scopes, API contracts, rate limiting, idempotency and audit live in the Agent application. Endpoint authorization metadata is defined once in `agent.contracts` and projected into runtime checks, capabilities, OpenAPI and `AGENT.md`. Resource operations delegate to the existing PassDeployer application/service boundaries.

The Agent app does not become a Docker runtime owner, deployment orchestrator, second share/permission model, second log database, or second shell security system.

The current production deployment path is the audited `Celery task -> DeployService -> DeploymentLifecycleExecutor -> RuntimeContract -> SwarmRuntimeAdapter` path. The legacy `DeployFacade` has been removed. `DeploymentOrchestrator` remains only as a Swarm-only build/runtime helper for focused integration and recovery coverage; it is not a non-Swarm compatibility path or the production lifecycle owner.

## Authentication

Browser authentication remains `SessionJWTAuthentication`. Agent access uses separate Bearer credentials.

Persistent Agent access credentials are stored as HMAC-SHA256 digests, expire and can be revoked independently. Enrollment credentials are stored hashed, expire quickly and become invalid after one exchange.

## Authorization

Agent authorization is an intersection:

`Agent scope` AND `existing PassDeployer User authorization` AND, for shared services, `ServiceShare action permission`.

A superuser flag never creates missing Agent scopes.

## API

The resource-oriented API covers services, plans, networks, volumes, deployments, immutable revisions, deployment logs, runtime service logs and restricted service-container shell sessions. The HTTP implementation is split by domain under `agent/apis/`; `agent/views.py` and `agent/apis.py` remain compatibility import surfaces.

Machine-readable discovery is available from:

- `GET /agent/v1/context` — combined identity, capability and Skill index with ETag/304 support; `?include=services` also includes the first paginated service list when authorized.
- `GET /agent/v1/capabilities`
- `GET /agent/v1/openapi.json`
- `GET /agent/v1/agent.md`
- `GET /agent/v1/deployments/help` — complete deployment/config/platform/lifecycle contract
- `POST /agent/v1/deployments/inspect` — ZIP project detection and configuration suggestions
- `GET /agent/v1/services/{service_id}/metrics` — observed runtime CPU/RAM usage plus Plan limits
- `POST /agent/v1/services/{service_id}/rebuild` — rebuild the service's active revision

## Enrollment

Database connection credentials are intentionally not included in normal service/database reads. A dedicated owner-only `service_database_credentials.read` scope exposes connection credentials through `GET /agent/v1/services/{service_id}/database-credentials?reveal=true`; this scope is high-risk and is not part of the default scope set.

The generated `AGENT.md` contains a temporary bootstrap credential only. The credential is single-use and short-lived. Exchanging it returns a normal access credential. Permanent credentials are never embedded in repository templates or URLs.

## Logs

Deployment lifecycle logs are `DeployLog` records and are queried through the existing deployment-log mechanism. Runtime application logs are `ServiceLogStream`/`ServiceLogEntry` records queried through `logs.query`. The Agent API keeps the two sources separate.

## Agent integration and efficiency

The Agent API exposes a stateless MCP Streamable HTTP adapter at
`POST /agent/v1/services/{service_id}/mcp`. It reuses the same Agent scopes,
service authorization, runtime tools and audit boundary as REST. Protocol
revisions `2026-07-28` and `2025-11-25` are supported. No MCP SDK dependency or
second authorization model is introduced.

The Context endpoint combines identity, capabilities and Skill links and
supports conditional ETag requests. OpenAPI and individual Skills remain
available as on-demand detailed contracts.

Workspace operations include bounded tree listing, multi-file reads and writes,
workspace search, and exact-context patching with SHA256 preconditions and
dry-run by default. The underlying managed file API remains the single
filesystem safety boundary. Batch limits are deliberately bounded.

Non-interactive command batches accept argv arrays and use the existing
runtime command validator. The PTY/WebSocket transport supports a streamed
command.batch message for sequential commands and interactive input. Shell
command responses can use summary/full output modes and explicit byte limits.

## Shell

Shell access delegates to the existing restricted shell subsystem. Commands are executed inside the authorized service runtime and retain existing forbidden-command/operator checks, path/workdir confinement, TTL, output limits, confirmation requirements and share permissions.

## Deployment inputs

Only verified inputs are advertised: ZIP/archive application deployments and database-native deployment. Git and existing-image deployment are intentionally not advertised as first-class Agent deployment inputs in this version.

## Security and operations

Important mutating operations support durable `Idempotency-Key` semantics. Agent-specific throttles are stricter for deployment, upload and shell actions. Audit records are sanitized and do not contain bearer/enrollment/shell credentials or plaintext service secrets.
