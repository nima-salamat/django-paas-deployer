# Real-world verification execution report

## 2026-12-17 shared-network safety follow-up

The complete regression suite was rerun after adding explicit network ID and driver assertions:

```text
> python -m pytest -q src/deployments/tests/test_swarm_runtime.py --tb=short
..................................................                       [100%]
50 passed in 0.27s
```

The following read-and-validate check exercised the actual Docker Desktop daemon. It did not create or remove resources:

```powershell
$env:DJANGO_SETTINGS_MODULE='config.settings'
$env:PYTHONPATH='src'
@'
import django
django.setup()
import docker
from deployments.core.swarm import SwarmRuntime
from deployments.common.exceptions import DeploymentError
client = docker.from_env()
def inspect():
    network = client.networks.get('proxy_net')
    return network.id, network.attrs['Driver'], network.attrs.get('Labels'), len(network.attrs.get('Containers') or {})
before = inspect()
print('BEFORE:', before, flush=True)
try:
    SwarmRuntime(client).ensure_network('proxy_net')
except DeploymentError as exc:
    print('RESULT:', exc.code, flush=True)
    assert exc.code == 'SWARM_NETWORK_DRIVER_MISMATCH'
else:
    raise AssertionError('Expected driver mismatch')
after = inspect()
print('AFTER:', after, flush=True)
assert before == after
print('PASS: existing network inspection unchanged')
'@ | python -
```

```text
BEFORE: ('e9038145403ed3eb4939143d2deb76863a7c53b810bd6ee8fec3fa604adc8816', 'bridge', {'managed-by': 'django-paas-deployer'}, 0)
RESULT: SWARM_NETWORK_DRIVER_MISMATCH
AFTER: ('e9038145403ed3eb4939143d2deb76863a7c53b810bd6ee8fec3fa604adc8816', 'bridge', {'managed-by': 'django-paas-deployer'}, 0)
PASS: existing network inspection unchanged
```

- PASS: `python -m pytest -q src/deployments/tests/test_swarm_runtime.py --tb=short` produced `50 passed in 0.59s`. The new regression verifies that an empty bridge network named `proxy_net` is not removed or recreated, even if it carries the generic `managed-by` label.
- PASS: on the Windows Docker Desktop daemon, `docker network inspect proxy_net --format '{{.Id}} {{.Driver}} {{json .Labels}} {{len .Containers}}'` identified the pre-existing network as bridge `e9038145403ed3eb4939143d2deb76863a7c53b810bd6ee8fec3fa604adc8816`, with the generic managed-by label and no attached containers. Invoking `SwarmRuntime(docker.from_env()).ensure_network('proxy_net')` with Django configured returned `SWARM_NETWORK_DRIVER_MISMATCH`, and a subsequent Docker SDK lookup confirmed the same ID and bridge driver. No Docker resource was created or removed in this check.
- FAIL/BLOCKED: a real Ready App deployment harness is not yet ownership-safe. Runtime creation uses the shared `proxy_net`, and Docker networks, volumes, images and database services do not consistently carry a unique test-run identifier. The `deployments` Celery queue is also hard-coded in the Ready App chain. The existing network check closes one destructive path, but does not make a deployment safe to run on the shared daemon.
- BLOCKED: GitHub Actions run `49903592734` showed its WordPress image build failed and its Native Ready App job failed during container initialization, before checkout or product tests. Full job logs were unavailable while the run remained in progress; a subsequent GitHub API request timed out during the TLS handshake. These observations do not establish the underlying pull or runner errors.
- NOT RUN: the prior ten-failure image run was not captured in full, so its complete output and individual root causes cannot be reconstructed from the earlier summary. A fresh isolated rerun with saved output remains necessary. Real Ready App lifecycle, platform/database matrix, runtime isolation and quota tests remain unverified.
- Next: propagate and enforce run ownership for every runtime resource, isolate the shared proxy and Celery routing, then run a committed-data external worker against disposable PostgreSQL and Redis before attempting WordPress/MariaDB deployment and ownership-checked cleanup. Capture complete output from the broader image run and completed CI jobs.

## 2026-12-17 continuation

- PASS: `src/app_catalog/tests/test_application_runtime_controls.py` passed all 12 tests against isolated PostgreSQL and Redis on Windows. The five earlier failures shared `install_wordpress()`, which passed an empty configuration although the WordPress catalog requires `wordpress_admin_email`. Supplying a valid email preserves catalog validation and allows the lifecycle assertions to run.
- PASS: the same catalog class passed all 12 tests in the backend image using a fresh test database and a disposable `/app/media` tmpfs. An earlier image run failed all 12 because the read-only project mount also made `/app/media` read-only; that was a test-environment configuration error.
- PASS: `src/app_catalog/tests/test_installation_hardening.py` passed all 6 tests in the backend image with isolated PostgreSQL and Redis. Three earlier tests lacked the required PostgreSQL database plan, while two mocked `validate_install_request()` using an obsolete single-plan return value instead of the current service-key-to-plan mapping.
- PASS: the external Celery worker database probe passed on Windows with an isolated PostgreSQL server and Redis broker. The worker read a committed user row and reported the same `test_paas_audit` database as the test process. The worker used a unique queue and stopped before database teardown.
- PASS: the same worker probe ran inside `paas-e2e-local/backend:119a10ce` with a fresh image-specific test database: 1 passed, 2 warnings. Source was mounted read-only and PostgreSQL and Redis were separate disposable containers.
- FAIL: the first backend-image worker-probe run reused a database migrated by the Windows Python environment. Flush failed because that schema differed from the backend image's installed Wagtail/Django versions. Use a fresh database for each dependency environment.
- PASS: a disposable backend-image container with `/var/run/docker.sock` mounted `:ro` used the Docker SDK to create bridge network `6069200b08af2345a9cc7d3e036419b91b261fb87ea5a64358b97d9f9732c312`. The run label and absence of attached containers were checked before the exact network ID was removed. This verifies daemon mutation through the read-only socket; it does not prove tenant access to the socket.
- BLOCKED: WSL's Docker command reports that Docker Desktop WSL integration is not enabled for Ubuntu-24.04. The Windows `desktop-linux` context reaches the existing Docker Desktop daemon. Enable Docker Desktop Settings > Resources > WSL Integration for Ubuntu-24.04 to expose that daemon inside WSL.
- NOT RUN: the existing Ready App deployment tests have not been proven safe for this shared daemon. They use `TestCase` with an external worker, do not start a worker attached to their test database, and do not establish run-specific ownership and teardown for all created runtime resources. The separate probe does not fix or validate that deployment harness.
- NOT RUN: framework and database deployment matrices, lifecycle and rollback, tenant isolation, runtime resource enforcement, BuildKit eviction and ownership-scoped cleanup. The host-config and FastAPI focused tests do not establish these runtime properties.
- FAIL: an image-based CI-style run with isolated media, PostgreSQL and Redis stopped at `--maxfail=10`: 10 failed, 19 passed, 6 skipped, 7 deselected. Failures included stale hardening-test plan fixtures and mock return shapes, missing WordPress administrator email in other fixtures, and rate-limit/status and message assertions requiring separate investigation. This is not a complete suite result. An earlier Windows run was interrupted after it became clear that tests wrote generated media to the existing working tree; no existing files were intentionally removed.

The Windows runs used the following commands after configuring the isolated database and Redis endpoints through `DB_*`, `DEPLOYMENT_LOG_DB_*`, `REDIS_URL`, `CELERY_BROKER_URL`, and `CELERY_RESULT_BACKEND`:

```powershell
pytest -q src/app_catalog/tests/test_application_runtime_controls.py --tb=short --reuse-db
$env:PAAS_DISPOSABLE_TEST_DB = '1'
pytest -q -m deployment_integration src/app_catalog/tests/integration/test_worker_database.py --reuse-db --tb=short
```

The worker probe requires an explicitly disposable database and broker. It flushes the Django test database; do not run it against a shared server or test database. It does not deploy a workload.

The image tests used `docker run --rm` with the repository mounted at `/app:ro`, explicit disposable database and Redis endpoints, and `--tmpfs /app/media:rw,size=128m` for the catalog class. The worker probe was invoked with `pytest -q -p no:cacheprovider -m deployment_integration src/app_catalog/tests/integration/test_worker_database.py --tb=short` and `PAAS_DISPOSABLE_TEST_DB=1`; the catalog class used `pytest -q -p no:cacheprovider src/app_catalog/tests/test_application_runtime_controls.py --tb=short`, and the hardening class used `pytest -q -p no:cacheprovider src/app_catalog/tests/test_installation_hardening.py --tb=short`.

The bounded broader run used `pytest -q -p no:cacheprovider -m 'not deployment_integration' --ignore=scripts --maxfail=10 --tb=line` inside the same isolated image arrangement. Archive converter tests on Windows used `pytest -q src/deployments/tests/test_converter.py --tb=short` and passed 6 tests; this does not prove runtime isolation.

Next: give the Ready App integration runner a disposable database and run-specific worker/queue, ensure committed transaction visibility, and implement ownership-verified runtime cleanup before running actual deployments. Reproduce and classify the remaining CI failure clusters without weakening assertions.

## 2026-12-17 volume storage safety implementation

The volume subsystem now reports declared allocation separately from measured bytes and physical enforcement. Docker's local volume driver is `MONITORED_ONLY`: it does not enforce `Volume.size_mb` and does not support verified resize. Requests for `HARD_ENFORCED` are rejected for this backend. Migration `services.0033_volume_requested_enforcement_mode` adds the requested mode with a backward-compatible `MONITORED_ONLY` default. API usage reports show measured bytes when Docker provides them and preserve unknown measurements as unknown.

New registry-owned Docker volumes receive stable volume and user labels plus service, application and deployment provenance. A test run ID can also be included. Existing-volume lookup and Docker name-conflict handling require exact volume/user IDs and required provenance before accepting a volume. Deletion and released-volume reclamation require matching registry volume and user IDs; a generic `managed-by` label or matching name alone is insufficient. Re-attached volumes may retain their immutable original service label while the registry row remains the current logical owner. When old labels cannot prove ownership, cleanup leaves the data and registry row for operator repair.

Focused tests after the ownership fix:

```text
> python -m pytest -q src/deployments/tests/test_volume_manager.py src/services/tests/test_volume_storage_quota.py src/services/tests/test_service_deletion_cleanup_contract.py --tb=short
................................................................         [100%]
66 passed in 12.28s
```

The database-backed run below used a dedicated PostgreSQL container and data volume plus Redis. Every resource carried `passdeployer.test_run=vol-dbtests-99b5fdb9a4e3`; readiness was checked before tests. A `finally` cleanup removed only resources with that exact label:

```text
RUN_ID=vol-dbtests-99b5fdb9a4e3 POSTGRES=127.0.0.1:52968 REDIS=127.0.0.1:52969
POSTGRES_READY=PASS REDIS_READY=PASS
COMMAND=python -m pytest -q src/services/tests/test_model_serializer_cache_contracts.py src/services/tests/test_volume_storage_quota.py src/services/tests/test_service_deletion_cleanup_contract.py src/deployments/tests/test_volume_manager.py --tb=short
.......................................................................  [100%]
71 passed in 163.21s (0:02:43)
PYTEST_EXIT_CODE=0
CLEANED_CONTAINER=vol-dbtests-99b5fdb9a4e3-postgres
CLEANED_CONTAINER=vol-dbtests-99b5fdb9a4e3-redis
CLEANED_VOLUME=vol-dbtests-99b5fdb9a4e3-pgdata
```

WSL Ubuntu-24.04 was used for an isolated Linux project-quota feasibility test. It formatted a new 160 MiB ext4 loop image, mounted it with `prjquota`, assigned project ID 1235, and applied a 4 MiB hard limit. The writer was root with `CAP_SYS_RESOURCE` removed to model restricted container root. The exact mount, image, loop device and unique workspace directory were cleaned afterward:

```text
LOOP=/dev/loop0 IMAGE=/mnt/e/Home/Projects/Deployer/django-paas-deployer/work/volume-quota-be5d49dd9992/quota.img
WRITE_EXIT=1 CAP_SYS_RESOURCE=DISABLED
dd: error writing '.../tenant/payload': Disk quota exceeded
Project         used    soft    hard  grace    used  soft  hard  grace
#1235     --    4096       0    4096              2     0     0
BYTES_WRITTEN=4190208 HARD_LIMIT_BYTES=4194304
HARD_PROJECT_QUOTA_WITH_CONTAINER_STYLE_ROOT=PASS
CLEANED_EXACT_TEST_PATH=/mnt/e/Home/Projects/Deployer/django-paas-deployer/work/volume-quota-be5d49dd9992
```

This proves ext4 project quotas can stop writes for a project-labeled directory when the writer lacks `CAP_SYS_RESOURCE`. It does not connect that filesystem to Docker volume provisioning. Docker Desktop's daemon runs in its own Linux VM; WSL integration is disabled, so the daemon cannot use this WSL mount. Hard enforcement therefore remains unsupported for this installation's Docker local driver.

The initial quota write ran as fully privileged WSL root and exceeded the limit. That test was invalid for the container threat model because `CAP_SYS_RESOURCE` can override quota limits. The corrected `setpriv --bounding-set=-sys_resource` run failed at the quota as expected. A disposable container from the actual backend image confirmed its default root lacks that capability:

```text
IMAGE_ID=sha256:076ca025bdf7c11b919315801090e119bac906a5019a298cfe835eca6823a240
RUN_ID=volume-capcheck-dcbb9fb7e80e
EXIT_CODE=0
RUNTIME_CAPABILITY_OUTPUT=UID= 0 CAP_EFF= 00000000a80425fb CAP_SYS_RESOURCE= False
RUNTIME_LABEL=volume-capcheck-dcbb9fb7e80e
CLEANED_CONTAINER=volume-capcheck-dcbb9fb7e80e
```

The real Docker manager path was rerun after enforcing strict identity checks. Its host-space preflight was stubbed because the Windows process cannot see the daemon's Linux root; volume create, inspect, idempotent ensure and removal were real Docker SDK operations:

```text
RUN_ID=volume-manager-6e2d8688c71b
BEFORE_REMOVE_ID=pd-volume-manager-6e2d8688c71b
BEFORE_REMOVE_DRIVER=local
BEFORE_REMOVE_LABELS={'managed-by': 'django-paas-deployer', 'passdeployer.application': 'app-volume-manager-6e2d8688c71b', 'passdeployer.created_deployment': 'dep-volume-manager-6e2d8688c71b', 'passdeployer.service': 'svc-volume-manager-6e2d8688c71b', 'passdeployer.test_run': 'volume-manager-6e2d8688c71b', 'passdeployer.user': 'usr-volume-manager-6e2d8688c71b', 'passdeployer.volume': 'vol-volume-manager-6e2d8688c71b', 'volume.name': 'pd-volume-manager-6e2d8688c71b'}
IDEMPOTENT_ENSURE=PASS
AFTER_REMOVE=ABSENT
```

Docker Desktop direct-volume test `volverify-979660cd02d4` created a labeled local volume with a declared 2 MiB size, wrote 8 MiB, and recreated the container. Docker accepted the write, retained the data, and reported 8.389 MB used. Cleanup removed only the volume and container carrying `passdeployer.test_run=volverify-979660cd02d4`. This confirms that local volume size metadata is not a physical quota and that data survives container recreation.

Docker Desktop reports `/var/lib/docker` as its engine root, but Windows Python cannot inspect that Linux VM path. `Volume.check_host_space(required_mb=2)` returned `(False, -1)` with `[WinError 3] The system cannot find the path specified`. A separate manager test stubbed the preflight to 4096 MiB and verified actual Docker create/inspect/remove and labels; this does not prove the real Windows preflight passes. A daemon-side free-space probe or an operator-configured reachable storage path remains necessary.

Remaining work:

- BLOCKED: connect Linux project quotas to Docker-host volume provisioning and verify enforcement through an actual application container. The WSL filesystem is not visible to Docker Desktop with its current integration setting.
- NOT IMPLEMENTED: physical online resize, periodic usage snapshots, storage eviction, BuildKit cache accounting/eviction, and destructive orphan reconciliation. Usage measurement is on demand; reconciliation remains read-only.
- NOT VERIFIED: application-level deletion under concurrent container attachment, backup/restore, and production storage drivers.
- PASS: focused ownership/quota/deletion tests, 71 isolated PostgreSQL/Redis model tests, and the isolated Linux ext4 hard-quota experiment.
- PASS: `python -m compileall -q` on all modified Python modules and `git diff --check`.
- PASS WITH ENVIRONMENT WARNINGS: `PYTHONPATH=src python manage.py makemigrations --check --dry-run` printed `No changes detected` and exited 0. It also reported the repository's existing Treebeard manager warnings and could not reach default Compose hosts `db` and `deployment-log-db` outside Compose; migration execution itself was exercised by the isolated PostgreSQL test run.

## 2026-12-17 host-space, usage snapshot, and deletion follow-up

### Host-space preflight — PASS (Docker Desktop local daemon and containerized client)

`Volume.check_host_space()` no longer calls `shutil.disk_usage()` on the Django client. It reads the connected daemon's `DockerRootDir` (or the operator-only daemon path `DOCKER_HOST_STORAGE_PATH`) and starts a bounded helper container on that same daemon. The helper mounts that daemon path read-only, has no network, drops all capabilities, is read-only, and has memory/CPU/PID limits. A missing image, inaccessible mount, bad result, or daemon error returns `(False, -1)`, and managed volume creation refuses to proceed. The helper image is pinned by digest and must already be present on the daemon; it is not pulled during preflight.

Verified on the actual Windows Docker Desktop Linux daemon, whose active context is `desktop-linux` and whose `DockerRootDir` is `/var/lib/docker`:

```text
DAEMON_PREFLIGHT {"ok": true, "free_mb": 968213, "docker_root": "/var/lib/docker"}
VOLUME_CREATED {"driver":"local","id":"pd-final-2c624b41d938","labels":{"managed-by":"django-paas-deployer", ..., "passdeployer.test_run":"2c624b41d9384841a0b1ff3c514f33de", ...}}
VOLUME_REMOVED {"name":"pd-final-2c624b41d938","present":false,"test_run":"2c624b41d9384841a0b1ff3c514f33de"}
```

The production `Volume.create()` path, without a preflight stub, also passed in the Docker/PostgreSQL integration test below. The same check passed from a disposable, read-only backend container with the Docker socket mounted read-only: `CONTAINERIZED_PREFLIGHT {"run_id":"storage-container-probe-4a5bc82c63804e948d47c3055646f315","result":[true,968212]}`. That client container exited with `--rm`; no test-run container remained. `python -m pytest src/deployments/tests/test_volume_manager.py -q` includes unit cases for Windows-style, local Linux, and remote TCP daemon roots and fail-closed inaccessible-path behavior.

BLOCKED: there is no remote Docker daemon configured here, so remote daemon behavior is covered by the fake-client path and the daemon-root mount contract, not by an actual remote host. The two available Docker contexts are local named-pipe contexts. A remote daemon must have the configured helper image and expose its Docker root as a mountable path to containers created by that daemon.

### Batch usage snapshots and real volume lifecycle — PASS

Added periodic volume usage snapshots every 15 minutes. One refresh fetches Docker's volume inventory once, performs one daemon-wide `df()`, and inspects container attachments in one filtered list operation. Measurements are matched to exact Docker volume names and registry volume/user labels. Missing, stale, ownership-mismatch, unknown, and error states remain explicit; service/application list serialization reads database snapshots and does not issue Docker calls. Aggregates become unavailable if any included volume lacks a current measurement. A regression test verifies eight registered volumes trigger exactly one `df()` call.

An isolated run used PostgreSQL, Redis, and Docker resources carrying `passdeployer.test_run=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201` (PostgreSQL `127.0.0.1:59964`, Redis `127.0.0.1:59966`). The exact test command was:

```powershell
$env:DB_NAME='deployment_logs'; $env:DB_USER='postgres'; $env:DB_PASSWORD='disposable-test-only'; $env:DB_HOST='127.0.0.1'; $env:DB_PORT='59964'
$env:DEPLOYMENT_LOG_DB_NAME='deployment_logs'; $env:DEPLOYMENT_LOG_DB_USER='postgres'; $env:DEPLOYMENT_LOG_DB_PASSWORD='disposable-test-only'; $env:DEPLOYMENT_LOG_DB_HOST='127.0.0.1'; $env:DEPLOYMENT_LOG_DB_PORT='59964'
$env:REDIS_URL='redis://127.0.0.1:59966/0'; $env:CELERY_BROKER_URL=$env:REDIS_URL; $env:SECRET_KEY='disposable-test-only'
python -m pytest -m deployment_integration src/services/tests/integration/test_volume_storage_docker.py -q
```

```text
.                                                                        [100%]
1 passed in 92.67s (0:01:32)
CLEANED_CONTAINER=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201-postgres OWNER=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201
CLEANED_CONTAINER=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201-redis OWNER=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201
CLEANED_VOLUME=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201-pgdata OWNER=storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201
PYTEST_EXIT_CODE=0
```

The test created three real, registry-labeled Docker volumes through `Volume.create()`, wrote 1 MiB into one volume from a real container, refreshed all three snapshots with exactly one real `df()` call, verified the service aggregate and running attachment, then verified deletion refusal while the writer was running and stopped. It removed the writer and all three exact volumes. Its `finally` cleanup verifies the writer label before forced container cleanup and fails loudly if any exact owned volume cannot be removed. The disposable PostgreSQL/Redis containers and data volume were removed only after each ownership label matched the run ID. The test source is `src/services/tests/integration/test_volume_storage_docker.py`; complete output is preserved in `work/storage-e2e-final-e6a66aa28f0b4ea48a90156912ad6201-pytest.log`.

The prior manual Docker/PostgreSQL snapshot probe independently measured 1,048,576 bytes on the written volume, 0 bytes on the other two, attached the writer in the snapshot, returned a 1 MiB service aggregate, and refused removal after the container stopped but remained attached. Its complete output is `work/storage-db-ac5d468bb704444382eb688889ee2243-integration-3.log`.

### Ownership-safe deletion and remaining storage items

The final Docker volume delete path now receives exact registry volume and user IDs and validates Docker ownership labels and provenance immediately before deletion. It lists running and stopped attachments, refuses on inspection errors or any attachment, and calls Docker removal without force. Service cleanup removes only containers carrying matching managed/service labels; a failed stop aborts cleanup. Released-volume reclamation passes the same identifiers and requires provenance. A Docker `409`/in-use race is covered by a regression test: deletion remains non-forced and the race is surfaced as a blocker. Read-only orphan reconciliation remains read-only.

PASS: focused storage/deletion tests:

```text
python -m pytest src/deployments/tests/test_volume_manager.py src/services/tests/test_volume_storage_quota.py src/services/tests/test_service_deletion_cleanup_contract.py src/app_catalog/tests/test_models_serializer_contracts.py -k 'not ApplicationInstanceModelAndSerializerTests' -q
77 passed, 3 deselected in 21.42s
```

One first run had 1 failure because the API transformed an explicit `error` snapshot into `stale`; this was fixed so explicit error remains visible while stale/error both remain unavailable for use/deletion. The rerun above passed. The serializer aggregate regression was separately run and passed (`1 passed in 0.06s`).

NOT IMPLEMENTED/VERIFIED: backup/restore workflow, automatic physical quota enforcement, BuildKit cache accounting/eviction, and destructive orphan cleanup remain outside this change. Local Docker volume `size_mb` remains monitoring/logical quota only. No backup restore or physical quota claim is made.

### Documentation/CI checks and broader suite result

The `requested_enforcement_mode` field and all snapshot fields are recorded in both the detailed services field reference and canonical source contract inventory. These checks now pass:

```text
python scripts/validate_documentation.py
 documentation validation: OK
python scripts/validate_documentation_contracts.py
 documentation contract validation: OK apis=377 routers=10 actions=9 models=92 fields=932
python manage.py makemigrations --check --dry-run
 No changes detected (exit 0; existing Treebeard and out-of-Compose DB-host warnings)
docker compose -f compose.yaml config --quiet
 docker config valid (warnings for unset optional interpolation variables)
docker compose -f compose.yaml -f compose.matrix-postgres.yaml config --quiet
 docker config valid (warnings for unset optional interpolation variables)
python -m compileall -q src
 PASS
```

The full local subtree suite remains **FAIL**, not passed: `python -m pytest src/deployments/tests src/services/tests src/app_catalog/tests -q` reported `83 failed, 1150 passed, 3 skipped, 7 deselected, 2 warnings, 18 subtests passed in 161.61s`. Full pytest output (381,342 bytes), including all failure tracebacks, is retained at `work/storage-broad-test-run.log`. The main failure clusters are (1) tests constructing `Service` without its required private network and Ready App WordPress installs without the required administrator email, (2) legacy source-text contract assertions that no longer match current implementations, and (3) unrelated existing Ready App/catalog/API behavior assertions. These failures are not represented as storage test passes. The new focused storage suite and actual Docker/PostgreSQL integration pass separately.

The GitHub Actions architecture-validation workflow itself was not triggered from this local run. Its documentation source coverage and canonical source contract steps were executed locally and pass, including the previously reported undocumented-field failure. CI image-pull/runner infrastructure has not been changed or claimed verified here.
