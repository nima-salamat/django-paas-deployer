# Django with a separate Celery worker

This project demonstrates a native PaaS Web process and Worker process sharing one application-owned Redis database service. The web process accepts a task request; the separate worker consumes a real Celery task, stores its result in Redis, and logs a distinctive execution message.

Required runtime environment:

- `DJANGO_SECRET_KEY`: secret-backed random key.
- `ALLOWED_HOSTS`: comma-separated assigned hostname and local health-check names.
- `CELERY_HOST` and `CELERY_PORT`: injected by the PaaS database binding.
- `E2E_SUBMISSION_TOKEN`: secret-backed bearer token required by task submission and inspection routes.
- `APP_VERSION`: optional display version.

The database binding uses prefix `CELERY`, alias `broker`, and provider reference `service:<redis-service-uuid>`. The `redis` Plan must be owned by the same account and share the application's private network. Redis is internal-only and is not the control-plane Redis container.

The PaaS configuration stores two native processes: one `web` replica using the detected image command and one `worker` replica running `celery -A config.celery_app worker --loglevel=info --concurrency=1`. It does not use the legacy Supervisor Celery mode or Celery Beat.

Submit a task with `POST /tasks/` and the `Authorization: Bearer <E2E_SUBMISSION_TOKEN>` header. Poll `GET /tasks/<task-id>/` with the same header until the returned state is `SUCCESS`. The E2E runner verifies task result, worker logs, public web response, revision process snapshot, and Swarm ownership labels.
