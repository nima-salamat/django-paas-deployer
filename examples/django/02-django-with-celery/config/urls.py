import hmac
import os

from django.conf import settings
from django.http import JsonResponse
from django.urls import path
from django.views.decorators.csrf import csrf_exempt

from config.celery_app import app as celery_app
from tasks.jobs import record_execution


def authorized(request):
    expected = os.environ.get("E2E_SUBMISSION_TOKEN", "")
    supplied = request.headers.get("Authorization", "")
    token = supplied.removeprefix("Bearer ")
    return bool(expected) and hmac.compare_digest(token, expected)


def home(request):
    return JsonResponse({"sample": "django-with-celery", "version": settings.APP_VERSION})


def health(request):
    return JsonResponse({"status": "ok", "sample": "django-with-celery"})


@csrf_exempt
def submit_task(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    if not authorized(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    execution_key = request.headers.get("X-Execution-Key", "")
    if not execution_key:
        return JsonResponse({"error": "X-Execution-Key required"}, status=400)
    result = record_execution.delay(execution_key)
    return JsonResponse({"task_id": result.id, "state": result.state}, status=202)


def task_status(request, task_id):
    if not authorized(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    result = celery_app.AsyncResult(task_id)
    return JsonResponse({"task_id": task_id, "state": result.state, "result": result.result if result.successful() else None})


urlpatterns = [
    path("", home),
    path("_health/", health),
    path("tasks/", submit_task),
    path("tasks/<str:task_id>/", task_status),
]
