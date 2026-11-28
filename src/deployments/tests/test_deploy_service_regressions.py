from pathlib import Path
from unittest.mock import Mock, patch

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_deploy_service_does_not_reference_undefined_config():
    source = (ROOT / "deployments/celery/services/deploy_service.py").read_text(
        encoding="utf-8"
    )
    assert 'getattr(config, "base_images", {})' not in source


def test_deploy_service_prefetch_database_failure_is_recoverable(monkeypatch):
    from django.db import OperationalError

    from deployments.celery.services.deploy_service import DeployService
    from deployments.common.exceptions import DeploymentError

    manager = Mock()
    manager.select_related.return_value.filter.return_value.first.side_effect = OperationalError(
        "database connection reset"
    )
    monkeypatch.setattr("deployments.celery.services.deploy_service.Deploy.objects", manager)

    with pytest.raises(DeploymentError) as raised:
        DeployService().execute(17, task_id="owned-task")

    assert raised.value.recoverable is True
    assert raised.value.code == "DEPLOYMENT_PREFETCH_DATABASE_UNAVAILABLE"


def test_deploy_service_missing_deploy_remains_a_noop(monkeypatch):
    from deployments.celery.services.deploy_service import DeployService

    manager = Mock()
    manager.select_related.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr("deployments.celery.services.deploy_service.Deploy.objects", manager)
    with patch("deployments.celery.services.deploy_service.acquire_service_deployment_lock") as lock:
        assert DeployService().execute(17, task_id="old-task") is None
    lock.assert_not_called()


def test_deploy_task_prefetch_failure_uses_owned_bounded_retry(monkeypatch):
    from celery.exceptions import Retry
    from django.db import OperationalError

    from deployments.celery import tasks

    first_query = Mock()
    first_query.select_related.return_value.filter.return_value.first.side_effect = OperationalError(
        "database connection reset"
    )
    owner_query = Mock()
    owner_query.filter.return_value.exists.return_value = True
    manager = Mock()
    manager.select_related.return_value = first_query.select_related.return_value
    manager.filter.return_value = owner_query.filter.return_value
    monkeypatch.setattr(tasks, "Deploy", Mock(objects=manager))
    retry = Mock(side_effect=Retry())
    monkeypatch.setattr(tasks.deploy, "retry", retry)
    execute = Mock()
    monkeypatch.setattr(tasks, "DeployService", Mock(return_value=Mock(execute=execute)))

    tasks.deploy.push_request(id="owned-task", retries=0)
    try:
        with pytest.raises(Retry):
            tasks.deploy.run("deploy-1")
    finally:
        tasks.deploy.pop_request()

    retry.assert_called_once()
    execute.assert_not_called()


def test_deploy_task_does_not_retry_prefetch_failure_after_owner_changes(monkeypatch):
    from django.db import OperationalError
    from deployments.celery import tasks
    from deployments.common.exceptions import DeploymentError

    first_query = Mock()
    first_query.select_related.return_value.filter.return_value.first.side_effect = OperationalError(
        "database connection reset"
    )
    manager = Mock()
    manager.select_related.return_value = first_query.select_related.return_value
    manager.filter.return_value.exists.return_value = False
    monkeypatch.setattr(tasks, "Deploy", Mock(objects=manager))
    retry = Mock()
    monkeypatch.setattr(tasks.deploy, "retry", retry)
    finalize = Mock()
    monkeypatch.setattr(tasks, "_finalize_owned_deployment_failure", finalize)

    tasks.deploy.push_request(id="stale-task", retries=0)
    try:
        with pytest.raises(DeploymentError) as raised:
            tasks.deploy.run("deploy-1")
    finally:
        tasks.deploy.pop_request()

    assert raised.value.recoverable is True
    retry.assert_not_called()
    finalize.assert_not_called()


def test_deploy_task_prefetch_retry_then_processes_same_owned_attempt(monkeypatch):
    from celery.exceptions import Retry
    from django.db import OperationalError
    from types import SimpleNamespace

    from deployments.celery import tasks

    deploy_item = SimpleNamespace(
        service_id="service-1",
        service=SimpleNamespace(plan=SimpleNamespace(platform="")),
        config={},
    )
    first_query = Mock()
    first_query.select_related.return_value.filter.return_value.first.side_effect = [
        OperationalError("temporary connection loss"), deploy_item
    ]
    owner_check = Mock()
    owner_check.exists.return_value = True
    cancellation_check = Mock()
    cancellation_check.exists.return_value = False
    manager = Mock()
    manager.select_related.return_value = first_query.select_related.return_value
    manager.filter.side_effect = [owner_check, cancellation_check]
    monkeypatch.setattr(tasks, "Deploy", Mock(objects=manager))
    retry = Mock(side_effect=Retry())
    monkeypatch.setattr(tasks.deploy, "retry", retry)
    execute = Mock()
    monkeypatch.setattr(tasks, "DeployService", Mock(return_value=Mock(execute=execute)))

    tasks.deploy.push_request(id="owned-task", retries=0)
    try:
        with pytest.raises(Retry):
            tasks.deploy.run("deploy-1")
    finally:
        tasks.deploy.pop_request()

    tasks.deploy.push_request(id="owned-task", retries=1)
    try:
        assert tasks.deploy.run("deploy-1") is None
    finally:
        tasks.deploy.pop_request()

    execute.assert_called_once_with(
        "deploy-1", task_id="owned-task", allow_owned_retry=True
    )


def test_deploy_task_prefetch_retry_exhaustion_uses_owned_failure_path(monkeypatch):
    from django.db import OperationalError
    from deployments.celery import tasks
    from deployments.common.exceptions import DeploymentError

    first_query = Mock()
    first_query.select_related.return_value.filter.return_value.first.side_effect = OperationalError(
        "database connection reset"
    )
    owner_check = Mock()
    owner_check.exists.return_value = True
    manager = Mock()
    manager.select_related.return_value = first_query.select_related.return_value
    manager.filter.return_value = owner_check
    monkeypatch.setattr(tasks, "Deploy", Mock(objects=manager))
    finalize = Mock()
    monkeypatch.setattr(tasks, "_finalize_owned_deployment_failure", finalize)
    retry = Mock()
    monkeypatch.setattr(tasks.deploy, "retry", retry)

    tasks.deploy.push_request(id="owned-task", retries=tasks.deploy.max_retries)
    try:
        with pytest.raises(DeploymentError):
            tasks.deploy.run("deploy-1")
    finally:
        tasks.deploy.pop_request()

    retry.assert_not_called()
    finalize.assert_called_once()


def test_deploy_task_retries_prefetch_when_database_also_prevents_owner_check(monkeypatch):
    from celery.exceptions import Retry
    from django.db import OperationalError
    from deployments.celery import tasks

    first_query = Mock()
    first_query.select_related.return_value.filter.return_value.first.side_effect = OperationalError(
        "database connection reset"
    )
    owner_check = Mock()
    owner_check.exists.side_effect = OperationalError("database still unavailable")
    manager = Mock()
    manager.select_related.return_value = first_query.select_related.return_value
    manager.filter.return_value = owner_check
    monkeypatch.setattr(tasks, "Deploy", Mock(objects=manager))
    retry = Mock(side_effect=Retry())
    monkeypatch.setattr(tasks.deploy, "retry", retry)
    finalize = Mock()
    monkeypatch.setattr(tasks, "_finalize_owned_deployment_failure", finalize)

    tasks.deploy.push_request(id="same-task-owner", retries=1)
    try:
        with pytest.raises(Retry):
            tasks.deploy.run("deploy-1")
    finally:
        tasks.deploy.pop_request()

    retry.assert_called_once()
    finalize.assert_not_called()


def test_deploy_task_cancellation_after_prefetch_retry_suppresses_execution(monkeypatch):
    from celery.exceptions import Retry
    from django.db import OperationalError
    from types import SimpleNamespace

    from deployments.celery import tasks

    deploy_item = SimpleNamespace(
        service_id="service-1",
        service=SimpleNamespace(plan=SimpleNamespace(platform="")),
        config={},
    )
    first_query = Mock()
    first_query.select_related.return_value.filter.return_value.first.side_effect = [
        OperationalError("temporary connection loss"), deploy_item
    ]
    owner_check = Mock()
    owner_check.exists.return_value = True
    cancellation_check = Mock()
    cancellation_check.exists.return_value = True
    manager = Mock()
    manager.select_related.return_value = first_query.select_related.return_value
    manager.filter.side_effect = [owner_check, cancellation_check]
    monkeypatch.setattr(tasks, "Deploy", Mock(objects=manager))
    retry = Mock(side_effect=Retry())
    monkeypatch.setattr(tasks.deploy, "retry", retry)
    execute = Mock()
    monkeypatch.setattr(tasks, "DeployService", Mock(return_value=Mock(execute=execute)))

    tasks.deploy.push_request(id="owned-task", retries=0)
    try:
        with pytest.raises(Retry):
            tasks.deploy.run("deploy-1")
    finally:
        tasks.deploy.pop_request()
    tasks.deploy.push_request(id="owned-task", retries=1)
    try:
        assert tasks.deploy.run("deploy-1") is None
    finally:
        tasks.deploy.pop_request()

    execute.assert_not_called()

