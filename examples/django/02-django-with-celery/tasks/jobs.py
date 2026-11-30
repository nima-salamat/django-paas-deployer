import logging
from datetime import datetime, timezone

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(bind=True, name="tasks.record_execution")
def record_execution(self, execution_key):
    result = {
        "task_id": self.request.id,
        "execution_key": execution_key,
        "executed_at": datetime.now(timezone.utc).isoformat(),
        "worker": "django-celery-e2e",
    }
    logger.info("DJANGO_E2E_TASK_EXECUTED %s", result)
    return result
