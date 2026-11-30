# Django with the assigned hostname configured

This positive routing test builds `ALLOWED_HOSTS` from the `ALLOWED_HOSTS` runtime environment variable. The E2E runner creates the Service, reads its actual `service_host` from the Service API, and then sets that hostname before deployment.

Required runtime environment:

- `DJANGO_SECRET_KEY`: secret-backed random key.
- `ALLOWED_HOSTS`: assigned `service_host` plus local health-check names.
- `APP_VERSION`: optional display version.

The project has no custom Dockerfile, database, Celery dependency, or worker. Expected public behavior is HTTP 200 from `/` and `/_health/` over HTTPS.
