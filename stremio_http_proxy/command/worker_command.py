import os

import click
from injector import inject

from stremio_http_proxy.command.abstract_command import AbstractCommand

DEFAULT_QUEUES = "downloads,transcode,default"


def _validate_autoscale(ctx, param, value):
    """Validate a ``MAX,MIN`` autoscale range before handing it to Celery."""
    if not value:
        return None
    parts = [part.strip() for part in str(value).split(",")]
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise click.BadParameter("expected MAX,MIN, e.g. 6,1")
    max_concurrency, min_concurrency = (int(part) for part in parts)
    # A zero-sized pool grows to MAX + 1 processes (documented Celery gotcha).
    if min_concurrency < 1 or max_concurrency < min_concurrency:
        raise click.BadParameter("expected 1 <= MIN <= MAX")
    return f"{max_concurrency},{min_concurrency}"


class WorkerCommand(AbstractCommand):
    """Command to start the Celery background worker."""

    command_name = "worker"

    @inject
    def __init__(self):
        pass

    def register_options(self, fn):
        fn = click.option(
            "--concurrency",
            "-c",
            default=int(os.environ.get("WORKER_CONCURRENCY", "2")),
            type=int,
            show_default=True,
            help="Number of worker processes (ignored when --autoscale is set).",
        )(fn)
        fn = click.option(
            "--autoscale",
            default=os.environ.get("WORKER_AUTOSCALE") or None,
            callback=_validate_autoscale,
            help="Grow the pool between MAX and MIN processes on demand, e.g. '6,1'.",
        )(fn)
        fn = click.option(
            "--pool",
            default=os.environ.get("WORKER_POOL") or None,
            help="Pool implementation: prefork (default), threads, gevent, eventlet.",
        )(fn)
        fn = click.option(
            "--queues",
            "-Q",
            default=os.environ.get("WORKER_QUEUES", DEFAULT_QUEUES),
            show_default=True,
            help="Comma-separated list of queues to consume from.",
        )(fn)
        fn = click.option(
            "--loglevel",
            "-l",
            default="info",
            show_default=True,
            help="Logging level for Celery worker.",
        )(fn)
        return fn

    def build_argv(
        self,
        concurrency: int = 2,
        queues: str = DEFAULT_QUEUES,
        loglevel: str = "info",
        autoscale: str | None = None,
        pool: str | None = None,
    ) -> list[str]:
        """Compose the Celery CLI arguments (``--autoscale`` replaces ``--concurrency``)."""
        if autoscale and pool and pool != "prefork":
            raise click.UsageError("--autoscale requires the prefork pool")

        argv = ["worker", f"--loglevel={loglevel}", f"--queues={queues}"]
        if pool:
            argv.append(f"--pool={pool}")
        if autoscale:
            argv.append(f"--autoscale={autoscale}")
        else:
            argv.append(f"--concurrency={concurrency}")
        return argv

    def run(
        self,
        concurrency: int = 2,
        queues: str = DEFAULT_QUEUES,
        loglevel: str = "info",
        autoscale: str | None = None,
        pool: str | None = None,
    ):
        from stremio_http_proxy.worker import celery_app

        celery_app.worker_main(
            argv=self.build_argv(
                concurrency=concurrency,
                queues=queues,
                loglevel=loglevel,
                autoscale=autoscale,
                pool=pool,
            )
        )
