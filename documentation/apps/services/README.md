# services

## Purpose

services is the durable workload-domain boundary. It owns user intent, processes, configuration, persistent resources, sharing, shell policy and immutable ServiceRevision snapshots.

## Why this boundary exists

The workload must outlive any single Celery worker, deployment attempt or runtime resource. services provides durable desired state and an immutable executable snapshot; deployments can then safely perform external side effects from that snapshot.

## Responsibilities

Service/process state; source/build/runtime intent; environment/secrets; endpoints/networks; volumes; databases; revisions; sharing; shell sessions/audits; lifecycle API; service-log access; prepaid runtime metering and owner-credit enforcement.

## Non-responsibilities

Docker/Swarm resource creation is deployments. Deploy history/base-image registry is deploy. Policy definitions are plans. Runtime log storage is logs. Catalog parsing is app_catalog.

## Documents

- [models.md](models.md)
- [runtime-billing.md](runtime-billing.md)
- [api.md](api.md)
- [serializers.md](serializers.md)
- [background.md](background.md)
- [tests.md](tests.md)

## Authority chain

```mermaid
flowchart LR
    Intent[Service desired state] --> Rev[Immutable ServiceRevision]
    Rev --> Dep[Deploy execution record]
    Dep --> Engine[Deployments engine]
    Engine --> Runtime[Docker / Swarm]
    Runtime --> Observe[Runtime observation]
    Observe --> Recon[Reconciliation]
    Recon --> Intent
```


~~~text
Service desired state
 -> ServiceRevision (immutable)
 -> deploy.Deploy (execution/provenance)
 -> deployments
 -> Docker/Swarm observation
~~~

active_revision is current release authority; selected_deploy is compatibility state.

## Security

Owner access and effective ServiceShare rules are rechecked server-side. Secret values are encrypted and versioned; normal APIs expose references/metadata, not plaintext.
Shell command parsing, authorization, path confinement, SSRF checks, and audit decisions remain in `services.shell`. The `services.shell_runtime` adapter owns Swarm task-to-container selection and Docker exec calls; `services.shell` re-exports its stable helper names for existing callers.

## Deletion and external-resource cleanup

Django receivers remain registered in `services.signals`, but they are thin
compatibility entrypoints rather than the implementation owner.

- `services.deletion.ServiceDeletionCoordinator` owns the lifecycle lock,
  deletion fence, protected-release ordering, cleanup-before-row-delete contract.
- `services.cleanup.service` owns service-wide Swarm/container, application
  image, volume and external-log cleanup.
- `services.cleanup.resources` owns Volume, PrivateNetwork and
  ServiceRevision-artifact cleanup.
- `services.signals` registers the receivers and re-exports the historical
  cleanup helper names so existing callers remain compatible.

The ownership checks remain fail-closed. A cleanup failure that historically
prevented deletion still propagates from the corresponding pre-delete path;
post-delete external-log cleanup remains best-effort because the primary row
has already been removed. Service deletion still cancels active deployments,
drains the Swarm group before touching volumes/images, proves registry/resource
ownership, and deletes Release rows before protected revision cascades.


## Invariants

1. Service desired state is durable.
2. ServiceRevision is immutable.
3. active_revision identifies the current executable release.
4. selected_deploy is not independent truth.
5. lifecycle_generation fences stale worker intent.
6. volume ownership is exclusive.
7. plan ceilings cannot be exceeded by tenant config.
8. Service API code does not become a second Docker runtime.

## Reading order

models.md -> serializers.md -> api.md -> background.md -> tests.md. Then ../deployments/execution/02-request-to-plan.md and 03-execution-lifecycle.md for execution crossings.


## Wagtail administration

The Wagtail Services surface keeps `Service`, `PrivateNetwork` and `Volume` as the configuration entry points and adds a read-only **Service inspection** view. It consolidates process definitions, endpoint/network/database bindings, volumes, revision/deployment history, sharing metadata, logical storage allocation and redacted security metadata. Secret values, encrypted secret ciphertext, database credential material and shell command/output are not displayed. The inspection view requires staff access plus `services.view_service`.

## Contract references

- [API reference](api.md)
- [Complete model field reference](field-reference.md)

## Detailed contracts

- [Detailed API reference](api-reference.md)

## Prepaid runtime billing

`src/services/billing.py` is the billing boundary for live Swarm service groups. It uses batched runtime inventory, immutable usage transactions, per-Service billing sessions and the existing lifecycle-fenced stop worker. See [runtime-billing.md](runtime-billing.md) for observation, rounding, credit, recovery and cut-over rules.
