# Agent API

The `agent` app exposes a stable versioned control-plane API at `/agent/v1/`.

## Architecture

Agent authentication, scopes, API contracts, rate limiting, idempotency and audit live in the Agent application. Endpoint authorization metadata is defined once in `agent.contracts` and projected into runtime checks, capabilities, OpenAPI and `AGENT.md`. Resource operations delegate to the existing PassDeployer application/service boundaries.

The Agent app does not become a Docker runtime owner, deployment orchestrator, second share/permission model, second log database, or second shell security system.

The current production deployment path is the audited `Celery task -> DeployService -> DeploymentLifecycleExecutor -> RuntimeContract -> SwarmRuntimeAdapter` path. The legacy `DeployFacade` has been removed. `DeploymentOrchestrator` remains only as a Swarm-only build/runtime helper for focused integration and recovery coverage; it is not a non-Swarm compatibility path or the production lifecycle owner.

## Authentication

Browser authentication remains `SessionJWTAuthentication`. Agent access uses separate Bearer credentials.

Persistent Agent access credentials are stored as deterministic SHA-256 digests, expire and can be revoked independently, and legacy HMAC-SHA256 credential rows remain accepted. Enrollment credentials use deterministic SHA-256 digests because they are cryptographically random, short-lived, and single-use; this keeps bootstrap exchange stable across application processes even if runtime secret configuration differs.

## Authorization

Agent authorization is an intersection:

`Agent scope` AND `existing PassDeployer User authorization` AND, for shared services, `ServiceShare action permission`.

A superuser flag never creates missing Agent scopes.

## API

The resource-oriented API covers services, plans, networks, volumes, deployments, immutable revisions, deployment logs, runtime service logs and restricted service-container shell sessions.

Machine-readable discovery is available from:

- `GET /agent/v1/capabilities`
- `GET /agent/v1/openapi.json`
- `GET /agent/v1/agent.md`

## Enrollment

The generated `AGENT.md` contains a normal Bearer access credential specifically issued for that Agent and intended for direct LLM/tool use. The credential is sensitive: use it internally, never disclose, echo, log, publish, or place it in URLs or source files, and reuse it for subsequent requests until it expires or is revoked.

The manifest also contains a short-lived enrollment credential for integrations that implement their own bootstrap/exchange flow. It is optional for normal LLM/tool use. Enrollment credentials are intentionally not the primary credential in the generated manifest.

## Logs

Deployment lifecycle logs are `DeployLog` records and are queried through the existing deployment-log mechanism. Runtime application logs are `ServiceLogStream`/`ServiceLogEntry` records queried through `logs.query`. The Agent API keeps the two sources separate.

## Shell

Shell access delegates to the existing restricted shell subsystem. Commands are executed inside the authorized service runtime and retain existing forbidden-command/operator checks, path/workdir confinement, TTL, output limits, confirmation requirements and share permissions.

## Deployment inputs

Only verified inputs are advertised: ZIP/archive application deployments and database-native deployment. Git and existing-image deployment are intentionally not advertised as first-class Agent deployment inputs in this version.

## Security and operations

Important mutating operations support durable `Idempotency-Key` semantics. Agent-specific throttles are stricter for deployment, upload and shell actions. Audit records are sanitized and do not contain bearer/enrollment/shell credentials or plaintext service secrets.

## Implementation map

The Agent efficiency adapter in `src/agent/apis/efficiency.py` provides the
combined Context endpoint, workspace batch operations, validated command batch
execution, and the service-scoped MCP Streamable HTTP interface. These views
reuse the existing Agent authentication, scope contracts, managed file API,
restricted shell, runtime tools, audit and idempotency boundaries.

## Repository documentation lookup

When an Agent is operating on a checked-out PassDeployer repository, use the repository-local lookup CLI before guessing which document or source file owns a feature:

```bash
python scripts/agent_docs.py search ServiceRevision --kind model --json
python scripts/agent_docs.py search "/agent/v1/services/{service_id}/rebuild" --kind api --json
python scripts/agent_docs.py search "runtime reconciliation" --kind system
python scripts/agent_docs.py audit --json
```

The CLI searches documentation headings/body and statically indexed Django model and URL declarations. It returns repository-relative paths and line numbers where available. It is navigation only: use the API guide, serializer, permissions and tests to confirm behavior. Full usage, result schema and static-analysis limits are in [Agent documentation search](../../reference/agent-documentation-search.md).

## Contract references

- [API reference](api.md)
- [Complete model field reference](field-reference.md)

The API reference is source-defined from `src/agent/contracts.py`; the machine-readable OpenAPI document remains the runtime schema.

## Detailed contracts

- [Detailed API reference](api.md)

- [Browser Agent management API](user-api.md)


## Unicode and request parsing

The Agent Messenger send-message endpoint accepts UTF-8 JSON and UTF-8
multipart text fields. Reaction add/remove endpoints accept UTF-8 JSON only.
The dedicated parsers in `src/agent/parsers.py` reject an explicitly
non-UTF-8 charset so Persian text cannot be silently decoded with a legacy
encoding. The shared production JSON renderer emits literal Unicode as UTF-8;
message bodies and reaction emoji remain user data and are not localized or
ASCII-converted.

## Messenger and Tickets

\`src/agent/apis/collaboration.py\` exposes the account owner's ordinary
Messenger chats and customer-owned Tickets through the Agent token. It
delegates to the existing application APIs so membership checks, block rules,
ticket ownership, rich-text sanitization, scheduled-delivery behavior, message
cache invalidation and durable event recording remain centralized.

Messenger E2EE/Matrix rooms are intentionally unsupported. Ticket staff/admin
operations and tickets owned by other users are also excluded. The Agent API
also exposes invite-code joins, caller-owned join-request listing/cancellation,
invite-link creation/revocation, message forwarding, reaction removal,
message pin/unpin, pinned-message listing, conversation deletion and permanent
history cleanup. Each operation has a dedicated scope (message
forwarding also requires read and send scopes); history cleanup in groups is
restricted to group owners/admins. Grant the new messenger.* and tickets.*
scopes explicitly; neither is included in the default Agent permission set.
