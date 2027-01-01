"""Celery worker entry point. The Celery app is configured by the composition root."""

import sys

from celery import Celery

from stremio_http_proxy.container.default_container import DefaultContainer

celery_app: Celery = DefaultContainer.getInstance().get(Celery)
# The container turns connection retry off so API publishes fail fast; the
# worker daemon must reconnect after a broker restart or a slow Redis startup.
celery_app.conf.broker_connection_retry = True
celery_app.conf.broker_connection_retry_on_startup = True

if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] != "worker":
        args = ["worker", *args]
    if not any(arg in args for arg in ("-l", "--loglevel")):
        args.extend(["--loglevel=info"])
    celery_app.worker_main(argv=args)
