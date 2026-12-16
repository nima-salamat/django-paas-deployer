# Real-world verification execution report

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
