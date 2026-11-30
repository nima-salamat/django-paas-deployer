from django.http import JsonResponse
from django.urls import path
from django.conf import settings


def home(request):
    return JsonResponse({"sample": "basic-no-celery", "version": settings.APP_VERSION})


def health(request):
    return JsonResponse({"status": "ok", "sample": "basic-no-celery"})


urlpatterns = [path("", home), path("_health/", health)]
