import json
import os
import subprocess
import sys

import click
import pytest
from celery import Celery
from celery import _state as celery_state
from celery.exceptions import TimeoutError as CeleryTimeoutError
from kombu.exceptions import OperationalError as KombuOperationalError

from stremio_http_proxy.command.beat_command import BeatCommand
from stremio_http_proxy.command.worker_command import DEFAULT_QUEUES, WorkerCommand, _validate_autoscale
from stremio_http_proxy.config.celery_config import CeleryConfig
from stremio_http_proxy.container.default_container import DefaultContainer
from stremio_http_proxy.manager.job_queue_manager import JobQueueError, JobQueueManager
from stremio_http_proxy.task_names import (
    ALL_QUEUES,
    CLEANUP_CACHE_TASK,
    DOWNLOAD_MEDIA_TASK,
    ENRICH_MEDIA_METADATA_TASK,
    FETCH_MEDIA_TASK,
    FETCH_NEXT_EPISODE_TASK,
    OPTIMIZE_MEDIA_TASK,
    QBITTORRENT_SYNC_TASK,
    TASK_QUEUE,
)


@pytest.fixture
def container(monkeypatch, tmp_path):
    previous_default = celery_state.default_app
    monkeypatch.setattr(
        "stremio_http_proxy.container.default_container.load_dotenv", lambda *a, **k: None
    )
    monkeypatch.setenv("APP_SECRET", "test-secret")
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    monkeypatch.setenv("CELERY_RESULT_BACKEND", "cache+memory://")
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    DefaultContainer.instance = None
    celery_state.set_default_app(None)
    celery_state._tls.current_app = None
    built = DefaultContainer.getInstance()
    yield built
    DefaultContainer.instance = None
    celery_state.set_default_app(previous_default)
    celery_state._tls.current_app = None


@pytest.fixture
def celery_app(container):
    return container.get(Celery)


def _load_all_tasks(app):
    app.loader.import_default_modules()
    return app


def test_celery_app_configuration(celery_app):
    assert celery_app.conf.task_default_queue == "default"
    assert celery_app.conf.task_serializer == "json"
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.worker_prefetch_multiplier == 1

    routes = celery_app.conf.task_routes
    assert routes[DOWNLOAD_MEDIA_TASK]["queue"] == "downloads"
    assert routes[OPTIMIZE_MEDIA_TASK]["queue"] == "transcode"
    assert routes[FETCH_MEDIA_TASK]["queue"] == "default"
    assert routes[FETCH_NEXT_EPISODE_TASK]["queue"] == "default"


def test_celery_worker_safety_configuration(celery_app):
    assert celery_app.conf.task_time_limit == 7200
    assert celery_app.conf.task_soft_time_limit == 7000
    transport = celery_app.conf.broker_transport_options
    assert transport["visibility_timeout"] == 14400
    assert transport["visibility_timeout"] >= celery_app.conf.task_time_limit
    assert transport["socket_connect_timeout"] > 0
    assert transport["socket_timeout"] >= 5  # shared with the worker consumer: not too tight
    assert celery_app.conf.broker_connection_retry is False
    assert celery_app.conf.broker_connection_retry_on_startup is False
    assert celery_app.conf.broker_connection_max_retries == 0


def test_publish_does_not_retry_or_stall(celery_app):
    assert celery_app.conf.task_publish_retry is False
    assert celery_app.conf.broker_connection_timeout > 0
    assert celery_app.conf.redis_socket_connect_timeout > 0
    assert celery_app.conf.redis_socket_timeout > 0


def test_celery_config_rejects_visibility_below_time_limit():
    with pytest.raises(ValueError):
        CeleryConfig(task_time_limit=7200, visibility_timeout=3600)


def test_container_makes_celery_app_the_default(celery_app):
    assert celery_state.default_app is celery_app
    assert celery_state.current_app.conf.broker_url == "memory://"


def test_every_contract_task_is_registered_in_the_app(celery_app):
    _load_all_tasks(celery_app)
    registered = set(celery_app.tasks.keys())
    missing = sorted(name for name in TASK_QUEUE if name not in registered)
    assert not missing, f"task names in TASK_QUEUE not registered: {missing}"


def test_task_routes_match_task_queue_contract(celery_app):
    routes = {name: route["queue"] for name, route in celery_app.conf.task_routes.items()}
    assert routes == TASK_QUEUE


def test_worker_consumes_every_queue_used_by_the_contract():
    consumed = {q.strip() for q in DEFAULT_QUEUES.split(",")}
    assert consumed == set(ALL_QUEUES)
    assert set(TASK_QUEUE.values()) <= consumed
    params = {p.name: p for p in WorkerCommand().to_click_command().params}
    assert params["queues"].default == DEFAULT_QUEUES


def test_beat_schedule_is_built_from_container_config(container):
    import importlib

    import stremio_http_proxy.beat as beat

    # beat.py is a process root: its module-level container is the current singleton
    importlib.reload(beat)
    assert beat.celery_app is container.get(Celery)
    schedule = beat.celery_app.conf.beat_schedule
    assert schedule["cleanup_cache"]["task"] == CLEANUP_CACHE_TASK
    assert schedule["cleanup_cache"]["schedule"] == 1800.0
    assert schedule["qbittorrent_sync"]["task"] == QBITTORRENT_SYNC_TASK
    assert schedule["qbittorrent_sync"]["schedule"] == float(container.qbittorrent_sync_interval_seconds)


def test_worker_module_exposes_configured_app(container):
    import importlib

    import stremio_http_proxy.worker as worker

    importlib.reload(worker)
    assert worker.celery_app is container.get(Celery)
    assert worker.celery_app.conf.broker_url == "memory://"


# --- JobQueueManager ---


class _RecordingApp:
    def __init__(self):
        self.sent = []

    def send_task(self, name, **kwargs):
        self.sent.append((name, kwargs))
        return type("R", (), {"id": "job-42"})()


def test_manager_sends_by_name_on_contract_queue_without_retry():
    app = _RecordingApp()
    manager = JobQueueManager(app)

    manager.enqueue_download("hash:1")
    job_id = manager.enqueue_fetch_media("series", "tt1:1:1", "tv")
    manager.enqueue_fetch_next_episode("series", "tt1:1:2", "tv", countdown=120)
    manager.enqueue_enrich_media_metadata(1, "tt1", "movie", None)
    assert manager.enqueue_optimize("hash:2") is True

    assert job_id == "job-42"
    expected = [
        (DOWNLOAD_MEDIA_TASK, "downloads", {"args": ["hash:1"], "kwargs": {}}),
        (FETCH_MEDIA_TASK, "default", {"args": [], "kwargs": {"content_type": "series", "content_id": "tt1:1:1", "category": "tv"}}),
        (FETCH_NEXT_EPISODE_TASK, "default", {"args": [], "kwargs": {"content_type": "series", "content_id": "tt1:1:2", "category": "tv"}}),
        (ENRICH_MEDIA_METADATA_TASK, "default", {"args": [], "kwargs": {"media_id": 1, "imdb_id": "tt1", "media_type": "movie", "season": None}}),
        (OPTIMIZE_MEDIA_TASK, "transcode", {"args": ["hash:2"], "kwargs": {}}),
    ]
    assert [(n, kw["queue"]) for n, kw in app.sent] == [(n, q) for n, q, _ in expected]
    for (name, kwargs), (_, _, payload) in zip(app.sent, expected):
        assert kwargs["retry"] is False
        assert kwargs["ignore_result"] is True  # no result backend consumer (hangs when Redis is down)
        assert kwargs["args"] == payload["args"]
        assert kwargs["kwargs"] == payload["kwargs"]
        json.dumps({"args": kwargs["args"], "kwargs": kwargs["kwargs"]})
    fetch_next = app.sent[2][1]
    assert fetch_next["countdown"] == 120


@pytest.mark.parametrize(
    "exc",
    [KombuOperationalError("down"), CeleryTimeoutError("slow"), TimeoutError(), ConnectionError()],
)
def test_manager_wraps_transport_errors_in_job_queue_error(exc):
    class FailingApp:
        def send_task(self, *a, **k):
            raise exc

    manager = JobQueueManager(FailingApp())
    with pytest.raises(JobQueueError):
        manager.enqueue_download("hash:1")


@pytest.mark.parametrize("exc", [TypeError("bad args"), KeyError("no such task")])
def test_manager_lets_programming_errors_propagate(exc):
    class BuggyApp:
        def send_task(self, *a, **k):
            raise exc

    manager = JobQueueManager(BuggyApp())
    with pytest.raises(exc.__class__):
        manager.enqueue_download("hash:1")


class _Inspector:
    def __init__(self, active=None, reserved=None, scheduled=None, error=None):
        self._active, self._reserved, self._scheduled, self._error = active, reserved, scheduled, error

    def active(self):
        if self._error:
            raise self._error
        return self._active

    def reserved(self):
        return self._reserved

    def scheduled(self):
        return self._scheduled


class _ControlApp:
    def __init__(self, inspector):
        self.control = type("C", (), {"inspect": lambda self_, timeout=None: inspector})()


def test_inspect_normalizes_none_to_empty_dicts():
    manager = JobQueueManager(_ControlApp(_Inspector(active=None, reserved=None, scheduled=None)))
    assert manager.inspect_tasks(timeout=0.1) == {"active": {}, "reserved": {}, "scheduled": {}}


def test_inspect_returns_worker_snapshot():
    snapshot = {"w1": [{"id": "t1"}]}
    manager = JobQueueManager(_ControlApp(_Inspector(active=snapshot, reserved={}, scheduled={})))
    assert manager.inspect_tasks()["active"] == snapshot


def test_inspect_timeout_is_passed_to_control_inspect():
    seen = {}

    class RecordingControl:
        def inspect(self, timeout=None):
            seen["timeout"] = timeout
            return _Inspector(active={}, reserved={}, scheduled={})

    app = type("A", (), {"control": RecordingControl()})()
    JobQueueManager(app).inspect_tasks(timeout=0.25)
    assert seen["timeout"] == 0.25


def test_inspect_raises_job_queue_error_on_transport_failure():
    manager = JobQueueManager(_ControlApp(_Inspector(error=KombuOperationalError("down"))))
    with pytest.raises(JobQueueError):
        manager.inspect_tasks()


def test_api_process_has_configured_default_celery_app():
    """Regression for the P1 bug: the API process never imported worker.py, so the
    default app had broker_url=None and every apply_async failed."""
    env = dict(os.environ)
    env.update(
        {
            "APP_SECRET": "test-secret",
            "CELERY_BROKER_URL": "memory://",
            "CELERY_RESULT_BACKEND": "cache+memory://",
        }
    )
    code = (
        "import celery\n"
        "import stremio_http_proxy.api\n"
        "from stremio_http_proxy.container.default_container import DefaultContainer\n"
        "from stremio_http_proxy.manager.job_queue_manager import JobQueueManager\n"
        "assert celery.current_app.conf.broker_url == 'memory://', celery.current_app.conf.broker_url\n"
        "assert celery.current_app.main != 'default'\n"
        "manager = DefaultContainer.getInstance().get(JobQueueManager)\n"
        "manager.enqueue_download('hash:1')\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


# --- CLI commands ---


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
