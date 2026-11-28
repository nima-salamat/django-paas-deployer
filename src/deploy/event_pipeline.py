"""Fault-tolerant durable journaling and projection for deployment lifecycle events."""

import logging
import re
import uuid
from datetime import datetime, timezone as datetime_timezone
from typing import Any

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import DeploymentEventOutbox


logger = logging.getLogger(__name__)

_OUTBOX_DISPATCH_CACHE_KEY = "deployer:deployment-event-outbox:dispatch"
_OUTBOX_DISPATCH_COALESCE_SECONDS = 30


def schedule_outbox_dispatch() -> None:
    """Wake the asynchronous outbox projector once per short event burst.

    The periodic Beat entry remains the recovery path if Redis or task publish
    is unavailable. This is a best-effort hook, never part of deployment
    correctness or the durable event write itself.
    """
    try:
        if not cache.add(
            _OUTBOX_DISPATCH_CACHE_KEY,
            "queued",
            timeout=_OUTBOX_DISPATCH_COALESCE_SECONDS,
        ):
            return
        from deployments.celery.tasks import dispatch_deployment_event_outbox

        dispatch_deployment_event_outbox.apply_async(kwargs={"batch_size": 100})
    except Exception:
        try:
            cache.delete(_OUTBOX_DISPATCH_CACHE_KEY)
        except Exception:
            pass
        logger.warning(
            "Unable to enqueue deployment outbox dispatch; periodic recovery will retry.",
            exc_info=True,
        )


def finish_outbox_dispatch() -> None:
    """Release the coalescing marker and queue a follow-up if backlog remains."""
    try:
        cache.delete(_OUTBOX_DISPATCH_CACHE_KEY)
    except Exception:
        logger.debug("Unable to clear deployment outbox coalescing marker.", exc_info=True)

    try:
        pending = DeploymentEventOutbox.objects.filter(
            dispatched_at__isnull=True,
        ).filter(
            Q(next_attempt_at__isnull=True)
            | Q(next_attempt_at__lte=timezone.now())
        ).exists()
    except Exception:
        # A failed check is not a reason to alter the durable outbox. Beat's
        # periodic fallback will retry when the database is reachable.
        logger.debug("Unable to inspect remaining deployment outbox events.", exc_info=True)
        return
    if pending:
        schedule_outbox_dispatch()
SENSITIVE_KEY_RE = re.compile(r"(password|secret|token|api[_-]?key|private[_-]?key|authorization)", re.I)
SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(password|secret|token|api[_-]?key|authorization)\s*([:=])\s*([^\s,;&]+)"
)
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
URL_USERINFO_RE = re.compile(r"(://)[^/@\s]+@")
SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:password|passwd|secret|token|api[_-]?key|access[_-]?key|authorization)=)[^&#\s]*"
)


def sanitize(value: Any) -> Any:
    """Remove credentials recursively before events leave the worker process."""
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if SENSITIVE_KEY_RE.search(str(key)) else sanitize(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        value = BEARER_RE.sub("Bearer [REDACTED]", value)
        value = URL_USERINFO_RE.sub(r"\1[REDACTED]@", value)
        value = SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", value)
        return SENSITIVE_VALUE_RE.sub(r"\1\2[REDACTED]", value)
    return value


class DeploymentEventPipeline:
    """Append sanitized lifecycle events to the durable outbox."""

    def __init__(self, deploy):
        self.deploy = deploy
        self.database = settings.DEPLOYMENT_LOG_DB_ALIAS
        self.channel_layer = get_channel_layer()
        self.group_name = f"deploy_{deploy.pk}"

    def record(
        self,
        event,
        *,
        exception: Exception | None = None,
        traceback_text: str = "",
        broadcast: bool = True,
    ) -> dict:
        timestamp = datetime.now(datetime_timezone.utc).isoformat()
        details = sanitize(event.details or {})
        event_type = self._event_type(event)
        payload = {
            "event_id": str(uuid.uuid4()),
            "trace_id": self._trace_id(),
            "deployment_id": str(self.deploy.pk),
            "service_id": str(self.deploy.service_id),
            "revision_id": str(getattr(self.deploy, "revision_id", "") or ""),
            "task_id": str(getattr(self.deploy, "execution_task_id", "") or ""),
            "runtime": str(details.get("runtime") or ""),
            "cluster": str(details.get("cluster") or ""),
            "resource": sanitize(details.get("resource") or {}),
            "timestamp": timestamp,
            "occurred_at": timestamp,
            "level": event.level.upper(),
            "stage": event.stage,
            "event": event_type,
            "event_type": event_type,
            "message": sanitize(event.message),
            "progress": event.progress,
            "details": details,
        }
        if exception:
            payload["exception_type"] = type(exception).__name__
            metadata = getattr(exception, "failure_metadata", None)
            if metadata:
                details = dict(payload.get("details") or {})
                details["failure"] = dict(metadata)
                payload["details"] = details
        if traceback_text:
            payload["traceback"] = sanitize(traceback_text)

        # Sanitize once more after every field, including exception metadata,
        # has been assembled. This is the payload persisted and projected.
        payload = sanitize(payload)


        # Durable outbox is the authoritative event journal. Deployment logs
        # and WebSocket delivery are projections handled by the dispatcher.
        try:
            DeploymentEventOutbox.objects.create(
                event_id=payload["event_id"],
                deployment_id=self.deploy.pk,
                service_id=str(self.deploy.service_id),
                event_type=event_type,
                stage=str(event.stage or "unknown")[:64],
                level=str(event.level or "info").lower()[:16],
                occurred_at=datetime.fromisoformat(timestamp),
                payload=payload,
            )
            # Do not dispatch before the durable outbox row commits. Burst
            # coalescing prevents one Celery message per build/log event.
            transaction.on_commit(schedule_outbox_dispatch)
        except Exception:
            logger.exception("Unable to persist deployment event for %s.", self.deploy.pk)

        return payload

    def _trace_id(self) -> str:
        try:
            from opentelemetry import trace
            context = trace.get_current_span().get_span_context()
            if context and context.is_valid:
                return format(context.trace_id, "032x")
        except Exception:
            pass
        return str(self.deploy.pk)

    @staticmethod
    def _is_terminal_event(event) -> bool:
        return str(getattr(event, "stage", "") or "") in {
            "deployment_completed",
            "deployment_failed",
            "cancelled",
            "rollback_completed",
            "rollback_failed",
        }

    def publish_payload(self, payload: dict) -> None:
        try:
            if self.channel_layer:
                async_to_sync(self.channel_layer.group_send)(
                    self.group_name,
                    {"type": "deployment.message", "payload": payload},
                )
        except Exception:
            logger.exception(
                "Unable to publish deployment event for %s.",
                self.deploy.pk,
            )

    @staticmethod
    def _event_type(event) -> str:
        details = event.details if isinstance(getattr(event, "details", None), dict) else {}
        explicit = str(details.get("event_type") or "").strip()
        if explicit:
            return explicit
        if event.stage == "image_build" and event.level in {"debug", "info"}:
            return "image.build.output"
        return f"deployment.{event.stage}.{event.level}"
