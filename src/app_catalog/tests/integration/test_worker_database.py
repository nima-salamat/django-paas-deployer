"""Verify that a separate Celery worker can read committed test data."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from celery import shared_task
from django.db import connection
from django.test import TransactionTestCase

pytestmark = [
    pytest.mark.deployment_integration,
    pytest.mark.skipif(
        os.environ.get("PAAS_DISPOSABLE_TEST_DB") != "1",
        reason="Requires an explicitly disposable test database and broker",
    ),
]


@shared_task(name="app_catalog.integration_database_probe")
def integration_database_probe(username):
    from users.models import User

    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        database = cursor.fetchone()[0]
    return {"database": database, "visible": User.objects.filter(username=username).exists()}


class ExternalWorkerDatabaseTests(TransactionTestCase):
    def test_worker_sees_committed_rows_in_the_same_test_database(self):
        from config.celery import app
        from users.models import User

        database = connection.settings_dict["NAME"]
        if not str(database).startswith("test_"):
            self.fail("The external worker requires a disposable test_ database")
        queue = "paas-worker-probe-" + uuid.uuid4().hex
        username = "worker-probe-" + uuid.uuid4().hex[:16]
        User.objects.create_user(username=username, email=username + "@example.invalid")
        environment = os.environ.copy()
        environment["DB_NAME"] = str(database)
        environment["DJANGO_SETTINGS_MODULE"] = "config.settings"
        environment["PYTHONPATH"] = os.pathsep.join(
            [str(Path(__file__).resolve().parents[3]), environment.get("PYTHONPATH", "")]
        )
        worker = subprocess.Popen(
            [sys.executable, "-m", "celery", "-A", "config", "worker", "-I",
             "app_catalog.tests.integration.test_worker_database", "--pool=solo",
             "--concurrency=1", "--without-gossip", "--without-mingle", "--without-heartbeat",
             "--loglevel=WARNING", "-Q", queue, "-n", queue + "@%h"],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            result = app.send_task("app_catalog.integration_database_probe", args=[username], queue=queue)
            self.assertEqual(result.get(timeout=60), {"database": database, "visible": True})
        finally:
            worker.terminate()
            try:
                worker.wait(timeout=20)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=10)
