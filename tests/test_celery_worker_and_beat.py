import click
import pytest

from stremio_http_proxy.command.beat_command import BeatCommand
from stremio_http_proxy.command.worker_command import WorkerCommand, _validate_autoscale
from stremio_http_proxy.worker import celery_app


def test_celery_app_configuration():
    assert celery_app.conf.task_default_queue == "default"
    assert celery_app.conf.task_serializer == "json"
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.worker_prefetch_multiplier == 1

    routes = celery_app.conf.task_routes
    assert routes["stremio_http_proxy.task.download_media_task"]["queue"] == "downloads"
    assert routes["stremio_http_proxy.task.optimize_media_task"]["queue"] == "transcode"
    assert routes["stremio_http_proxy.task.fetch_media_task"]["queue"] == "default"
    assert routes["stremio_http_proxy.task.fetch_next_episode_task"]["queue"] == "default"


def test_worker_and_beat_commands():
    worker_cmd = WorkerCommand()
    assert worker_cmd.command_name == "worker"

    beat_cmd = BeatCommand()
    assert beat_cmd.command_name == "beat"


def test_worker_command_exposes_pool_options():
    params = {param.name for param in WorkerCommand().to_click_command().params}

    assert {"concurrency", "autoscale", "pool", "queues", "loglevel"} <= params


def test_worker_argv_without_autoscale():
    argv = WorkerCommand().build_argv(concurrency=3, queues="downloads", loglevel="info")

    assert argv == ["worker", "--loglevel=info", "--queues=downloads", "--concurrency=3"]


def test_worker_argv_autoscale_replaces_concurrency():
    argv = WorkerCommand().build_argv(
        concurrency=3, queues="downloads", loglevel="info", autoscale="6,1"
    )

    assert "--autoscale=6,1" in argv
    assert not any(arg.startswith("--concurrency") for arg in argv)


def test_worker_argv_with_prefork_pool():
    argv = WorkerCommand().build_argv(
        queues="downloads", loglevel="info", autoscale="6,1", pool="prefork"
    )

    assert "--pool=prefork" in argv


def test_worker_argv_rejects_autoscale_on_non_prefork_pool():
    with pytest.raises(click.UsageError):
        WorkerCommand().build_argv(
            queues="downloads", loglevel="info", autoscale="6,1", pool="threads"
        )


def test_autoscale_validation():
    assert _validate_autoscale(None, None, None) is None
    assert _validate_autoscale(None, None, "6,1") == "6,1"
    assert _validate_autoscale(None, None, " 6 , 1 ") == "6,1"

    for invalid in ("6", "6,1,2", "a,1", "1,6", "6,0", "-1,2"):
        with pytest.raises(click.BadParameter):
            _validate_autoscale(None, None, invalid)


def test_celery_worker_safety_configuration():
    assert celery_app.conf.task_time_limit == 7200
    assert celery_app.conf.task_soft_time_limit == 7000
    assert celery_app.conf.broker_transport_options.get("visibility_timeout") == 14400


def test_qbittorrent_sync_task_registered_in_worker_and_beat(monkeypatch):
    import importlib

    assert "stremio_http_proxy.task.qbittorrent_sync_task" in celery_app.conf.include
    assert celery_app.conf.task_routes["stremio_http_proxy.task.qbittorrent_sync_task"]["queue"] == "default"

    monkeypatch.delenv("QBITTORRENT_SYNC_INTERVAL_SECONDS", raising=False)
    import stremio_http_proxy.beat as beat
    importlib.reload(beat)
    assert beat.celery_app.conf.beat_schedule["qbittorrent_sync"]["schedule"] == 30.0

    monkeypatch.setenv("QBITTORRENT_SYNC_INTERVAL_SECONDS", "45")
    importlib.reload(beat)
    assert beat.celery_app.conf.beat_schedule["qbittorrent_sync"]["schedule"] == 45.0

    monkeypatch.setenv("QBITTORRENT_SYNC_INTERVAL_SECONDS", "")
    importlib.reload(beat)
    assert beat.celery_app.conf.beat_schedule["qbittorrent_sync"]["schedule"] == 30.0
