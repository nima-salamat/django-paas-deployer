# Basic Django without Celery

This project checks archive inspection, Django detection, image build, public routing, and HTTP health without Celery, Redis, a background worker, or a database service. Its SQLite database is in memory and no request touches it. The platform's inspected Django renderer does not run migrations or `collectstatic` automatically.

Required runtime environment:

- `DJANGO_SECRET_KEY`: secret-backed random key.
- `ALLOWED_HOSTS`: comma-separated assigned hostname plus local health-check names.
- `APP_VERSION`: optional version label; the runner supplies a test value.

The PaaS-generated web command is expected to detect `config.wsgi:application`. The project has no custom process graph. `/` and `/_health/` return JSON identifying this sample and version.

Deploy its root-level ZIP using an existing `APP/docker` Plan. The E2E runner creates this through the public Service and Deploy APIs and checks the returned hostname, actual runtime, and public HTTPS responses.
