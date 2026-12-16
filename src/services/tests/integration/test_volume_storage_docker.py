"""Real Docker and PostgreSQL storage snapshot/deletion integration test.

Run explicitly with an isolated PostgreSQL database and:
    pytest -m deployment_integration src/services/tests/integration/test_volume_storage_docker.py -q
"""

from __future__ import annotations

import uuid

import docker.errors
import pytest
from django.conf import settings
from django.contrib.auth import get_user_model

from deployments.core.exceptions import VolumeError
from deployments.core.manager.client_manager import Client
from deployments.core.manager.volume_manager import Volume as DockerVolume
from deployments.core.volume_storage import refresh_volume_usage_snapshots
from plans.models import Plan
from services.models import PrivateNetwork, Service, Volume


@pytest.mark.deployment_integration
@pytest.mark.django_db(databases=["default"])
def test_real_docker_storage_snapshot_and_owned_deletion(monkeypatch):
    run_id = f"storage-it-{uuid.uuid4().hex[:16]}"
    user = get_user_model().objects.create_user(
        username=run_id,
        email=f"{run_id}@example.invalid",
        password="disposable-test-only",
    )
    plan = Plan.objects.create(
        name=run_id,
        platform="docker",
        plan_type="APP",
        max_cpu=1,
        max_ram=512,
        max_storage=1,
        price_per_hour=0,
        storage_type="SSD",
    )
    network = PrivateNetwork.objects.create(name=run_id, user=user)
    service = Service.objects.create(
        name=run_id[:30],
        user=user,
        plan=plan,
        network=network,
        source_kind=Service.SourceKind.IMAGE,
    )
    client = Client().client
    rows = []
    managers = []
    writer = None
    try:
        for index in range(3):
            row = Volume.objects.create(
                name=f"data-{index}-{run_id[-6:]}",
                user=user,
                service=service,
                size_mb=128,
            )
            rows.append(row)
            manager = DockerVolume(
                name=row.get_docker_volume_name(),
                size_mb=row.size_mb,
                require_managed=True,
                volume_id=str(row.pk),
                user_id=str(user.pk),
                service_id=str(service.pk),
                test_run_id=run_id,
            )
            managers.append(manager)
            raw = manager.create()  # Includes the real daemon-side free-space preflight.
            raw.reload()
            assert raw.attrs["Labels"]["passdeployer.test_run"] == run_id

        writer = client.containers.run(
            settings.DOCKER_STORAGE_PROBE_IMAGE,
            command=[
                "python",
                "-c",
                "import time; p=b'x'*1048576; f=open('/data/payload','wb'); "
                "f.write(p); f.close(); print('WROTE_BYTES='+str(len(p),),flush=True); time.sleep(90)",
            ],
            detach=True,
            labels={
                "managed-by": "django-paas-deployer",
                "passdeployer.test_run": run_id,
                "passdeployer.service": str(service.pk),
            },
            volumes={managers[0].name: {"bind": "/data", "mode": "rw"}},
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit="64m",
            pids_limit=16,
        )
        assert writer.labels["passdeployer.test_run"] == run_id

        calls = {"df": 0}
        real_df = client.df

        def counted_real_df():
            calls["df"] += 1
            return real_df()

        monkeypatch.setattr(client, "df", counted_real_df)
        result = refresh_volume_usage_snapshots(client)
        for row in rows:
            row.refresh_from_db()

        assert result["df_calls"] == 1
        assert calls["df"] == 1
        assert result["measured"] >= 3
        assert rows[0].storage_usage_bytes >= 1024 * 1024
        assert any(item["id"] == writer.id for item in rows[0].storage_attachments)
        aggregate = service.get_actual_storage_usage()
        assert aggregate["measured_usage_available"] is True
        assert aggregate["measured_used_bytes"] >= 1024 * 1024

        with pytest.raises(VolumeError, match="while containers are attached"):
            managers[0].remove()
        writer.stop(timeout=5)
        with pytest.raises(VolumeError, match="while containers are attached"):
            managers[0].remove()

        writer.remove(force=False)
        writer = None
        for manager in managers:
            manager.remove()
            with pytest.raises(docker.errors.NotFound):
                client.volumes.get(manager.name)
    finally:
        if writer is not None:
            try:
                writer.stop(timeout=5)
            except Exception:
                pass
            try:
                writer.reload()
            except docker.errors.NotFound:
                writer = None
            labels = dict((writer.attrs.get("Config", {}) or {}).get("Labels") or {}) if writer is not None else {}
            if writer is not None and labels.get("passdeployer.test_run") != run_id:
                raise AssertionError("Refusing cleanup of a writer without this test-run ownership label.")
            if writer is not None:
                try:
                    writer.remove(force=True)
                except docker.errors.NotFound:
                    pass
        for manager in managers:
            try:
                manager.remove()
            except Exception as exc:
                raise AssertionError(
                    f"Failed to clean test-owned volume {manager.name!r} for run {run_id}: {exc}"
                ) from exc
