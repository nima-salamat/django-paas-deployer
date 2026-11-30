# Django deployment examples

These small projects exercise the archive upload and Django detection path in Django PaaS Deployer. They contain no custom Dockerfiles.

## Projects

| Project | Purpose | Runtime dependencies |
| --- | --- | --- |
| [01-basic-no-celery](django/01-basic-no-celery/README.md) | Basic public Django app with a health endpoint | Django, Gunicorn, WhiteNoise |
| [02-django-with-celery](django/02-django-with-celery/README.md) | Django web process plus a separate Celery worker using a PaaS-managed Redis service | Django, Gunicorn, WhiteNoise, Celery with Redis support |
| [03-allowed-hosts-configured](django/03-allowed-hosts-configured/README.md) | Public host explicitly supplied in `ALLOWED_HOSTS` | Django, Gunicorn, WhiteNoise |
| [04-allowed-hosts-missing](django/04-allowed-hosts-missing/README.md) | Intentional public-host rejection while local health checks remain valid | Django, Gunicorn, WhiteNoise |

Every positive public-host scenario uses the `service_host` returned by the API. The negative scenario intentionally excludes it. The apps use environment-provided `DJANGO_SECRET_KEY` and have no deployment hostname in source.

The basic sample sets SQLite to in-memory storage and never runs migrations or accesses the database. The inspected Django renderer does not automatically run Django migrations or `collectstatic`; it installs dependencies and starts the detected WSGI/ASGI entrypoint. WhiteNoise is included so projects can serve static files if added later, but the samples have no static assets.

## Integration testing

Use an authorized active PaaS user and the public API's normal archive upload flow. The automated E2E runner and production VPS evidence report are not part of these sample projects yet. Do not store credentials, ZIP artifacts, or runtime manifests in this directory. The Celery scenario requires an existing eligible `APP/docker` Plan and `DB/redis` Plan; never create or modify production Plans for the test.
