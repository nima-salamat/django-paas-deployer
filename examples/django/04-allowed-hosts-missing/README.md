# Django with the assigned hostname intentionally missing

This negative test intentionally permits only `localhost` and `127.0.0.1`. The runner must not add the assigned hostname. The expected public HTTPS request is rejected by Django with HTTP 400 and a `DisallowedHost` log entry, while the process can remain running and its local health check can still succeed.

The project has no custom Dockerfile, database, Celery dependency, or worker. Do not change its `ALLOWED_HOSTS` for a production deployment. The result is a platform observation, not a passing public application check.
