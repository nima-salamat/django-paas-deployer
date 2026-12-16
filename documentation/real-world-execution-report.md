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
