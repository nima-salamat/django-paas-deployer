from django.conf import settings
from django.http import JsonResponse
from django.urls import path


def home(request):
    return JsonResponse({"sample": "allowed-hosts-configured", "version": settings.APP_VERSION})


def health(request):
    return JsonResponse({"status": "ok", "sample": "allowed-hosts-configured"})


urlpatterns = [path("", home), path("_health/", health)]
