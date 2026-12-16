from pathlib import Path

from django.conf import settings


def test_volume_usage_snapshot_beat_task_routes_to_a_consumed_worker_queue():
    task_name = "deployments.celery.tasks.refresh_volume_usage_snapshots"

    scheduled = settings.CELERY_BEAT_SCHEDULE["refresh_volume_usage_snapshots"]
    assert scheduled["task"] == task_name
    assert settings.CELERY_TASK_ROUTES[task_name]["queue"] == "operations"

    # The generic worker also consumes the default "celery" queue. Routing
    # storage maintenance to "operations" makes it available to the dedicated
    # deployment worker as well, matching other volume/cache maintenance jobs.
    repository_root = Path(__file__).resolve().parents[3]
    compose = (repository_root / "compose.yaml").read_text(encoding="utf-8")
    generic_worker = compose.split("\n  celery:", 1)[1].split(
        "\n  # ============================================================", 1
    )[0]
    deployment_worker = compose.split("  deployment-worker:", 1)[1].split(
        "\n  # ============================================================", 1
    )[0]
    assert "celery,deployments,operations" in generic_worker
    assert "-Q" in deployment_worker
    assert "deployments,operations" in deployment_worker
