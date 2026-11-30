import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = False
ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("ALLOWED_HOSTS", "").split(",")
    if host.strip()
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
INSTALLED_APPS = ["django.contrib.staticfiles"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.middleware.common.CommonMiddleware",
]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
APP_VERSION = os.environ.get("APP_VERSION", "development")

CELERY_HOST = os.environ["CELERY_HOST"]
CELERY_PORT = os.environ.get("CELERY_PORT", "6379")
CELERY_BROKER_URL = f"redis://{CELERY_HOST}:{CELERY_PORT}/0"
CELERY_RESULT_BACKEND = f"redis://{CELERY_HOST}:{CELERY_PORT}/1"
CELERY_TASK_IGNORE_RESULT = False
CELERY_RESULT_EXTENDED = True
