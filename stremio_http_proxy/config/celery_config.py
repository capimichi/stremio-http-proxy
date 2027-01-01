from pydantic import BaseModel, model_validator


class CeleryConfig(BaseModel):
    """Celery app configuration, built once by the composition root from env."""

    app_name: str = "stremio-http-proxy"
    broker_url: str = "redis://localhost:6379/0"
    result_backend: str = "redis://localhost:6379/0"
    timezone: str = "Europe/Rome"
    task_time_limit: int = 7200
    task_soft_time_limit: int = 7000
    visibility_timeout: int = 14400
    broker_connection_timeout: float = 2.0
    socket_connect_timeout: float = 2.0
    socket_timeout: float = 10.0
    redis_socket_connect_timeout: float = 2.0
    redis_socket_timeout: float = 10.0

    @model_validator(mode="after")
    def _visibility_at_least_time_limit(self) -> "CeleryConfig":
        # A download longer than visibility_timeout would be redelivered mid-flight.
        if self.visibility_timeout < self.task_time_limit:
            raise ValueError(
                f"visibility_timeout ({self.visibility_timeout}) must be >= task_time_limit ({self.task_time_limit})"
            )
        return self
