from pathlib import Path

from django.conf import settings


def test_volume_usage_snapshot_beat_task_routes_to_a_consumed_worker_queue():
    task_name = "deployments.celery.tasks.refresh_volume_usage_snapshots"

    scheduled = settings.CELERY_BEAT_SCHEDULE["refresh_volume_usage_snapshots"]
    assert scheduled["task"] == task_name
    assert settings.CELERY_TASK_ROUTES[task_name]["queue"] == "operations"

    # The production deployment worker explicitly consumes operations.
    # A missing route would send Beat messages to the default "celery"
    # queue, which no worker in this Compose topology consumes.
    repository_root = Path(__file__).resolve().parents[3]
    compose = (repository_root / "compose.yaml").read_text(encoding="utf-8")
    worker = compose.split("  deployment-worker:", 1)[1].split(
        "\n  # ============================================================", 1
    )[0]
    assert "-Q" in worker
    assert "deployments,operations" in worker
