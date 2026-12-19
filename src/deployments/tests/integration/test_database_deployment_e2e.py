"""Real Docker integration coverage for tenant database Service deployments.

This test deliberately enters through run_db_deploy rather than constructing
database containers directly. It exercises the immutable Deploy revision,
lifecycle generation fence, DBDeployer, registry-backed default data volume,
credential setup, stop/redeploy, and owner-scoped service cleanup.
"""

from __future__ import annotations

import os
import time
import uuid

import docker
import pytest

RUN_ID = os.environ.get("PASSDEPLOYER_TEST_RUN_ID", "local-db-e2e")


PLATFORMS = [
    pytest.param("mariadb", id="mariadb"),
    pytest.param("mysql", id="mysql"),
    pytest.param("postgresql", id="postgresql"),
    pytest.param("mongodb", id="mongodb"),
    pytest.param("redis", id="redis"),
]


_DATA_PATHS = {
    "mysql": "/var/lib/mysql",
    "mariadb": "/var/lib/mysql",
    "postgresql": "/var/lib/postgresql/data",
    "mongodb": "/data/db",
    "redis": "/data",
}


def _database_config(platform: str, database: str, *, run_id: str) -> dict[str, str]:
    password = f"DbE2e-{uuid.uuid4().hex[:20]}-Pass"
    username = f"pd_{uuid.uuid4().hex[:8]}"
    config = {
        "database": database,
        "passdeployer.test_run": run_id,
    }
    if platform in {"mysql", "mariadb"}:
        config.update(
            {
                "root_password": f"Root-{uuid.uuid4().hex[:20]}-Pass",
                "username": username,
                "password": password,
            }
        )
    elif platform == "postgresql":
        config.update({"username": username, "password": password})
    elif platform == "mongodb":
        config.update({"username": "root", "password": password})
    elif platform == "redis":
        config.update({"password": password})
    return config


def _run(container, command, *, environment=None) -> str:
    result = container.exec_run(command, environment=environment)
    raw = result.output
    output = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    assert result.exit_code == 0, (
        f"Command failed in {container.name}: {command!r}\n"
        f"exit_code={result.exit_code}\n{output}"
    )
    return output.strip()


def _database_operation(container, platform: str, config: dict, marker: str, *, write: bool) -> str:
    database = config["database"]
    password = config["password"]
    if platform in {"mysql", "mariadb"}:
        client = "mysql" if platform == "mysql" else "mariadb"
        table = "passdeployer_e2e_marker"
        statements = [
            f"CREATE TABLE IF NOT EXISTS {table} (id VARCHAR(96) PRIMARY KEY, value VARCHAR(255) NOT NULL)"
        ]
        if write:
            statements.append(
                f"INSERT INTO {table}(id,value) VALUES('{marker}','{marker}') "
                "ON DUPLICATE KEY UPDATE value=VALUES(value)"
            )
        statements.append(f"SELECT value FROM {table} WHERE id='{marker}'")
        command = [
            client, "--protocol=tcp", "-h", "127.0.0.1", "-P", "3306",
            "-u", config["username"], "-D", database, "-Nse", "; ".join(statements),
        ]
        output = _run(container, command, environment={"MYSQL_PWD": password})
        return output.splitlines()[-1].strip()

    if platform == "postgresql":
        table = "passdeployer_e2e_marker"
        statements = [
            f"CREATE TABLE IF NOT EXISTS {table} (id VARCHAR(96) PRIMARY KEY, value VARCHAR(255) NOT NULL)"
        ]
        if write:
            statements.append(
                f"INSERT INTO {table}(id,value) VALUES('{marker}','{marker}') "
                "ON CONFLICT (id) DO UPDATE SET value=EXCLUDED.value"
            )
        statements.append(f"SELECT value FROM {table} WHERE id='{marker}'")
        command = [
            "psql", "-h", "127.0.0.1", "-p", "5432", "-U", config["username"],
            "-d", database, "-v", "ON_ERROR_STOP=1", "-At", "-c", "; ".join(statements),
        ]
        output = _run(container, command, environment={"PGPASSWORD": password})
        return output.splitlines()[-1].strip()

    if platform == "mongodb":
        js = ""
        if write:
            js += (
                f"db.passdeployer_e2e.updateOne({{_id:'{marker}'}},"
                f"{{$set:{{value:'{marker}'}}}},{{upsert:true}});"
            )
        js += f"print(db.passdeployer_e2e.findOne({{_id:'{marker}'}}).value)"
        output = _run(
            container,
            [
                "mongosh", "--quiet", "--host", "127.0.0.1", "--port", "27017",
                "--username", config["username"], "--password", password,
                "--authenticationDatabase", "admin", database, "--eval", js,
            ],
        )
        return output.splitlines()[-1].strip()

    if platform == "redis":
        key = f"passdeployer:e2e:{marker}"
        auth = [
            "redis-cli",
            "--raw",
            "--no-auth-warning",
            "-h",
            "127.0.0.1",
            "-p",
            "6379",
            "-a",
            password,
        ]
        if write:
            ping = _run(container, auth + ["PING"])
            if ping != "PONG":
                raise RuntimeError(f"Redis authenticated PING returned {ping!r}")
            set_result = _run(container, auth + ["SET", key, marker])
            if set_result != "OK":
                raise RuntimeError(f"Redis SET returned {set_result!r}")
            # Force an RDB snapshot before the task is stopped/recreated.
            save_result = _run(container, auth + ["SAVE"])
            if save_result != "OK":
                raise RuntimeError(f"Redis SAVE returned {save_result!r}")
            rdb_size = _run(
                container,
                ["sh", "-c", "test -s /data/dump.rdb && wc -c </data/dump.rdb"],
            )
            if not rdb_size.isdigit() or int(rdb_size) <= 0:
                raise RuntimeError(
                    f"Redis acknowledged SAVE but /data/dump.rdb is missing or empty: {rdb_size!r}"
                )
        return _run(container, auth + ["GET", key]).strip()

    raise AssertionError(f"Unsupported test platform: {platform}")


def _wait_database_marker(
    container,
    platform,
    config,
    marker,
    *,
    write,
    phase: str,
    timeout=180,
):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            container.reload()
            if container.status != "running":
                last_error = f"container status is {container.status}"
            else:
                value = _database_operation(container, platform, config, marker, write=write)
                if value == marker:
                    return
                last_error = f"expected marker {marker!r}, got {value!r}"
                if platform == "redis":
                    try:
                        rdb_state = _run(
                            container,
                            [
                                "sh",
                                "-c",
                                "if [ -s /data/dump.rdb ]; then wc -c </data/dump.rdb; else echo missing-or-empty; fi",
                            ],
                        )
                    except Exception as exc:
                        rdb_state = f"{type(exc).__name__}: {exc}"
                    last_error += f"; /data/dump.rdb={rdb_state!r}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(1)
    container.reload()
    raise AssertionError(
        f"{platform} {phase} never returned its persisted marker: {last_error}\n"
        f"state={container.attrs.get('State')}\n"
        f"logs={container.logs(tail=120).decode('utf-8', 'replace')}"
    )


def _swarm_task_container_diagnostics(client, state, *, log_tail: int = 80) -> list[dict]:
    """Capture exact Swarm task/container evidence when no healthy task is found."""
    diagnostics = []
    for task in getattr(state, "tasks", ()) or ():
        row = {
            "task_id": str(getattr(task, "task_id", "") or ""),
            "desired_state": str(getattr(task, "desired_state", "") or ""),
            "state": str(getattr(task, "state", "") or ""),
            "node_id": str(getattr(task, "node_id", "") or ""),
            "container_id": str(getattr(task, "container_id", "") or ""),
            "error": str(getattr(task, "error", "") or ""),
            "message": str(getattr(task, "message", "") or ""),
            "exit_code": getattr(task, "exit_code", None),
        }
        container_id = row["container_id"]
        if container_id:
            try:
                container = client.containers.get(container_id)
                container.reload()
                attrs = getattr(container, "attrs", {}) or {}
                config = attrs.get("Config") or {}
                labels = dict(config.get("Labels") or {})
                row["container_status"] = str(getattr(container, "status", "") or "")
                row["container_state"] = dict(attrs.get("State") or {})
                row["swarm_labels"] = {
                    key: labels.get(key)
                    for key in (
                        "com.docker.swarm.task.id",
                        "com.docker.swarm.service.id",
                        "com.docker.swarm.service.name",
                        "com.docker.swarm.node.id",
                    )
                    if labels.get(key) is not None
                }
                raw_logs = container.logs(
                    stdout=True,
                    stderr=True,
                    tail=max(1, int(log_tail)),
                )
                row["container_logs"] = (
                    raw_logs.decode("utf-8", "replace")
                    if isinstance(raw_logs, bytes)
                    else str(raw_logs or "")
                )[-12000:]
            except docker.errors.NotFound:
                row["container_lookup"] = "not-found-on-connected-daemon"
            except Exception as exc:
                row["container_diagnostic_error"] = f"{type(exc).__name__}: {exc}"
        diagnostics.append(row)
    return diagnostics


def _primary_swarm_task_container(client, service_name: str):
    """Resolve the current local task container for an owned Swarm database service."""
    from deployments.core.swarm import SwarmRuntime

    runtime = SwarmRuntime(client)
    container = runtime.primary_task_container(service_name)
    if container is None:
        # Capture the authoritative service/task observation only on failure.
        state = runtime.inspect_service(service_name)
        raise AssertionError(
            f"Swarm service {service_name!r} has no accessible running task container. "
            f"state={state!r}; "
            f"task_containers={_swarm_task_container_diagnostics(client, state)!r}"
        )
    return runtime, container


def _remove_test_network_after_drain(
    client,
    network_name: str,
    *,
    test_run_id: str,
    timeout: float = 20.0,
) -> None:
    """Remove only this run's network after Swarm has detached its endpoints.

    Swarm service removal and overlay-network endpoint cleanup are asynchronous.
    Poll the network's live inspection state for a bounded interval; never
    force-disconnect an endpoint or remove a network while attachments remain.
    """
    try:
        network = client.networks.get(str(network_name))
    except docker.errors.NotFound:
        return

    network.reload()
    deadline = time.monotonic() + max(float(timeout), 0.0)
    while True:
        attrs = network.attrs or {}
        labels = dict(attrs.get("Labels") or {})
        if (
            labels.get("managed-by") != "django-paas-deployer"
            or labels.get("passdeployer.test_run") != str(test_run_id)
        ):
            raise AssertionError(
                "test network ownership mismatch; resource preserved: "
                f"name={network_name!r}, labels={labels!r}"
            )

        attachments = dict(attrs.get("Containers") or {})
        if not attachments:
            network.remove()
            return

        if time.monotonic() >= deadline:
            # Include only Docker endpoint metadata needed to identify why
            # cleanup did not converge; do not disconnect or delete by name.
            remaining = {
                str(container_id): {
                    key: str(details.get(key) or "")
                    for key in ("Name", "EndpointID", "IPv4Address", "IPv6Address")
                }
                for container_id, details in attachments.items()
                if isinstance(details, dict)
            }
            raise AssertionError(
                "owned test network still has endpoints after the drain timeout; "
                f"resource preserved: name={network_name!r}, "
                f"timeout_seconds={float(timeout)}, endpoints={remaining!r}"
            )

        time.sleep(0.25)
        network.reload()


def _queue_database_deploy(service, config, *, name: str, version: float):
    from core.global_settings.config import SERVICE_STATUS_CHOICES
    from deploy.models import Deploy
    from deployments.celery.tasks import run_db_deploy
    from deployments.core.state.manager import StateManager
    from services.lifecycle import bump_lifecycle

    generation = bump_lifecycle(service.pk, desired_state="running")
    service.refresh_from_db()
    StateManager.transition_service(
        service.pk,
        SERVICE_STATUS_CHOICES.QUEUED,
        update_fields={"task_id": None},
        expected_lifecycle_generation=generation,
        expected_desired_state="running",
    )
    service.refresh_from_db()
    previous = service.selected_deploy
    deploy = Deploy.objects.create(
        name=name,
        service=service,
        version=version,
        config=dict(config),
        previous_deploy=previous,
    )
    assert deploy.expected_lifecycle_generation == generation

    task_id = str(uuid.uuid4())
    result = run_db_deploy.apply(
        args=[str(deploy.pk)],
        task_id=task_id,
        throw=True,
    )
    assert result.successful(), result.result
    deploy.refresh_from_db()
    service.refresh_from_db()
    from deploy.models import DeploymentStatusChoices

    assert deploy.status == DeploymentStatusChoices.SUCCEEDED, deploy.error_message
    assert service.status == SERVICE_STATUS_CHOICES.RUNNING
    assert service.desired_state == "running"
    assert service.active_revision_id == deploy.revision_id
    return deploy


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.django_db(transaction=True, databases=["default", "deployment_logs"])
@pytest.mark.deployment_integration
def test_database_service_deploys_persists_and_cleans_up_via_paas_lifecycle(platform, monkeypatch):
    from core.global_settings.config import (
        NameChoices,
        PlanTypeChoices,
        SERVICE_STATUS_CHOICES,
        StorageTypeChoices,
    )
    from deploy.models import Deploy
    from deployments.celery.services.stop_service import StopService
    from deployments.core.manager.volume_manager import Volume as DockerVolume
    from deployments.core.manager.network_manager import Network
    from services.lifecycle.fencing import bump_lifecycle
    from services.models import PrivateNetwork, Service, Volume as RegistryVolume
    from services.signals import delete_service_with_runtime_cleanup
    from plans.models import Plan
    from users.models import User

    # The production default mirror is operator-managed and is not guaranteed
    # to contain every upstream database tag. This integration matrix tests the
    # DB runtime lifecycle itself against official public images, independently
    # of the deployment environment's private mirror availability.
    monkeypatch.setattr(
        "deployments.core.db_deployer.MIRROR_DOCKER",
        "docker.io/library",
    )
    client = docker.from_env(timeout=30)
    endpoint = str(client.api.base_url).lower()
    if endpoint.startswith(("tcp://", "ssh://", "https://")) or not endpoint.startswith(
        ("unix://", "npipe://", "http+docker://local")
    ):
        client.close()
        pytest.fail(f"Database E2E requires a local Docker daemon; found {endpoint}")
    client.ping()

    run_id = f"{RUN_ID}-{uuid.uuid4().hex[:12]}-{platform}"
    slug = f"db-{platform}-{uuid.uuid4().hex[:8]}"
    docker_network = None
    service = None
    tenant = None
    plan = None
    private_network = None
    registry_volume = None
    cleanup_errors = []
    config = _database_config(platform, f"pd{uuid.uuid4().hex[:10]}", run_id=run_id)
    marker = f"persist-{uuid.uuid4().hex}"
    container_name = None
    first_deploy = None
    second_deploy = None

    try:
        tenant = User.objects.create_user(
            username=f"e2e_{slug}"[:32],
            email=f"{slug}@example.invalid",
        )
        plan = Plan.objects.create(
            name=NameChoices.BRONZE,
            platform=platform,
            plan_type=PlanTypeChoices.DB,
            max_cpu=1,
            max_ram=1024,
            max_storage=4,
            price_per_hour=0,
            storage_type=StorageTypeChoices.SSD,
        )
        private_network = PrivateNetwork.objects.create(
            name=slug[:50],
            user=tenant,
        )
        network_name = private_network.get_docker_network_name()
        docker_network = Network(
            network_name,
            "bridge",
            internal=False,
            attachable=True,
            labels={"passdeployer.test_run": run_id},
        ).ensure()
        service = Service.objects.create(
            name=slug[:30],
            user=tenant,
            plan=plan,
            network=private_network,
            desired_state="stopped",
            read_only=False,
        )
        container_name = service.get_docker_service_name()

        first_deploy = _queue_database_deploy(
            service,
            config,
            name=f"{platform}-v1",
            version=1.0,
        )
        # Swarm migration must retain the test-run label from the managed
        # bridge network so final cleanup can prove ownership of the overlay.
        docker_network = client.networks.get(network_name)
        docker_network.reload()
        network_labels = dict(docker_network.attrs.get("Labels") or {})
        assert network_labels.get("managed-by") == "django-paas-deployer"
        assert network_labels.get("passdeployer.test_run") == run_id, network_labels

        runtime, container = _primary_swarm_task_container(client, container_name)
        labels = dict(container.labels or {})
        assert labels.get("managed-by") == "django-paas-deployer", labels
        assert labels.get("platform-type") == "DB", labels
        assert labels.get("platform") == platform, labels
        assert labels.get("passdeployer.service") == str(service.pk), labels
        assert labels.get("passdeployer.deployment") == str(first_deploy.pk), labels
        service_state = runtime.inspect_service(container_name)
        assert service_state is not None
        assert service_state.restart_condition == "on-failure", service_state

        registry_volume = RegistryVolume.objects.get(service=service)
        docker_volume_name = registry_volume.get_docker_volume_name()
        volume = client.volumes.get(docker_volume_name)
        volume.reload()
        volume_labels = dict(volume.attrs.get("Labels") or {})
        assert volume_labels.get("managed-by") == "django-paas-deployer"
        assert volume_labels.get("passdeployer.volume") == str(registry_volume.pk)
        assert volume_labels.get("passdeployer.user") == str(tenant.pk)
        assert volume_labels.get("passdeployer.service") == str(service.pk)
        assert any(
            mount.get("Destination") == _DATA_PATHS[platform]
            and mount.get("Name") == docker_volume_name
            for mount in (container.attrs.get("Mounts") or [])
        ), container.attrs.get("Mounts")

        _wait_database_marker(
            container,
            platform,
            config,
            marker,
            write=True,
            phase="initial-write",
        )

        # Stop through the actual service lifecycle worker. The registry row
        # and named Docker volume must remain present for the next deployment.
        StopService().execute(service.pk)
        service.refresh_from_db()
        assert service.status == SERVICE_STATUS_CHOICES.STOPPED
        assert client.volumes.get(docker_volume_name) is not None

        second_deploy = _queue_database_deploy(
            service,
            config,
            name=f"{platform}-v2",
            version=2.0,
        )
        runtime, container = _primary_swarm_task_container(client, container_name)
        second_labels = dict(container.labels or {})
        assert second_labels.get("passdeployer.service") == str(service.pk), second_labels
        assert second_labels.get("passdeployer.deployment") == str(second_deploy.pk), second_labels
        second_mounts = container.attrs.get("Mounts") or []
        assert any(
            mount.get("Destination") == _DATA_PATHS[platform]
            and mount.get("Name") == docker_volume_name
            for mount in second_mounts
        ), second_mounts
        assert client.volumes.get(docker_volume_name) is not None
        _wait_database_marker(
            container,
            platform,
            config,
            marker,
            write=False,
            phase="after-redeploy",
        )

        StopService().execute(service.pk)
        service.refresh_from_db()
        assert service.status == SERVICE_STATUS_CHOICES.STOPPED
        delete_service_with_runtime_cleanup(service.pk)
        assert not Service.objects.filter(pk=service.pk).exists()
        with pytest.raises(docker.errors.NotFound):
            client.services.get(container_name)
        remaining_tasks = client.containers.list(
            all=True,
            filters={"label": f"passdeployer.service={service.pk}"},
        )
        assert not remaining_tasks, [
            {
                "id": item.id,
                "name": item.name,
                "status": item.status,
                "labels": dict(item.labels or {}),
            }
            for item in remaining_tasks
        ]
        with pytest.raises(docker.errors.NotFound):
            client.volumes.get(docker_volume_name)
        assert not RegistryVolume.objects.filter(pk=registry_volume.pk).exists()

    finally:
        # Best-effort recovery is strictly scoped to this service's labels and
        # registry identity. No resource is ever removed by a guessed name.
        if service is not None:
            try:
                # Successful lifecycle cleanup deletes the Service row; its
                # in-memory instance must not be refreshed again in finally.
                if Service.objects.filter(pk=service.pk).exists():
                    service.refresh_from_db()
                    if str(service.status).lower() not in {
                        str(SERVICE_STATUS_CHOICES.STOPPED).lower(),
                        str(SERVICE_STATUS_CHOICES.FAILED).lower(),
                    }:
                        StopService().execute(service.pk)
                        service.refresh_from_db()
                    if str(service.status).lower() in {
                        str(SERVICE_STATUS_CHOICES.STOPPED).lower(),
                        str(SERVICE_STATUS_CHOICES.FAILED).lower(),
                    }:
                        delete_service_with_runtime_cleanup(service.pk)
            except Exception as exc:
                cleanup_errors.append(f"service cleanup: {type(exc).__name__}: {exc}")

            if container_name:
                try:
                    from deployments.core.swarm import SwarmRuntime

                    runtime = SwarmRuntime(client)
                    remaining_services = runtime.service_names_for_service(str(service.pk))
                    candidates = client.containers.list(
                        all=True,
                        filters={"label": f"passdeployer.service={service.pk}"},
                    )
                    expected_deployments = {
                        str(item.pk)
                        for item in (first_deploy, second_deploy)
                        if item is not None
                    }
                    if remaining_services and candidates:
                        cleanup_errors.append(
                            "owned Swarm service still exists; task containers preserved: "
                            f"services={remaining_services!r}, "
                            f"containers={[item.id for item in candidates]!r}"
                        )
                    else:
                        for candidate in candidates:
                            candidate.reload()
                            owner = dict(candidate.labels or {})
                            if (
                                owner.get("managed-by") == "django-paas-deployer"
                                and owner.get("passdeployer.service") == str(service.pk)
                                and owner.get("platform-type") == "DB"
                                and owner.get("platform") == platform
                                and owner.get("passdeployer.deployment") in expected_deployments
                            ):
                                candidate.remove(force=True)
                            else:
                                cleanup_errors.append(
                                    "database task container ownership mismatch; resource preserved: "
                                    f"id={candidate.id}, labels={owner!r}"
                                )
                except docker.errors.NotFound:
                    pass
                except Exception as exc:
                    cleanup_errors.append(f"container cleanup: {type(exc).__name__}: {exc}")

        if registry_volume is not None:
            try:
                registry_volume.refresh_from_db()
                DockerVolume(
                    name=registry_volume.get_docker_volume_name(),
                    require_managed=True,
                    service_id=str(service.pk),
                    volume_id=str(registry_volume.pk),
                    user_id=str(tenant.pk),
                ).remove()
            except RegistryVolume.DoesNotExist:
                pass
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                cleanup_errors.append(f"volume cleanup: {type(exc).__name__}: {exc}")

        if docker_network is not None:
            try:
                _remove_test_network_after_drain(
                    client,
                    private_network.get_docker_network_name(),
                    test_run_id=run_id,
                    timeout=20.0,
                )
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                cleanup_errors.append(f"network cleanup: {type(exc).__name__}: {exc}")

        if private_network is not None:
            try:
                private_network.delete()
            except Exception as exc:
                cleanup_errors.append(f"private network row cleanup: {type(exc).__name__}: {exc}")
        if plan is not None:
            try:
                plan.delete()
            except Exception as exc:
                cleanup_errors.append(f"plan row cleanup: {type(exc).__name__}: {exc}")
        if tenant is not None:
            try:
                tenant.delete()
            except Exception as exc:
                cleanup_errors.append(f"test tenant cleanup: {type(exc).__name__}: {exc}")
        client.close()
        if cleanup_errors:
            raise AssertionError("Database E2E ownership-scoped cleanup incomplete: " + "; ".join(cleanup_errors))
