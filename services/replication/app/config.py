"""Configuration for Replication Service."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    service_name: str = "replication"
    version: str = "0.2.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./replication.db")
    internal_service_token: str = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    node_registry_url: str = os.getenv("NODE_REGISTRY_URL", "http://node-registry:8003")
    metadata_service_url: str = os.getenv("METADATA_SERVICE_URL", "http://metadata:8002")
    default_replication_factor: int = int(os.getenv("REPLICATION_FACTOR", "2"))
    http_timeout_seconds: float = float(os.getenv("HTTP_TIMEOUT_SECONDS", "5"))
    worker_interval_seconds: float = float(os.getenv("WORKER_INTERVAL_SECONDS", "2"))
    task_max_attempts: int = int(os.getenv("TASK_MAX_ATTEMPTS", "5"))
    task_in_progress_timeout_seconds: float = float(
        os.getenv("TASK_IN_PROGRESS_TIMEOUT_SECONDS", "60")
    )
    enable_background_worker: bool = (
        os.getenv("ENABLE_BACKGROUND_WORKER", "true").lower() == "true"
    )


def load_settings() -> Settings:
    return Settings(
        service_name="replication",
        version="0.2.0",
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./replication.db"),
        internal_service_token=os.getenv("INTERNAL_SERVICE_TOKEN", ""),
        node_registry_url=os.getenv("NODE_REGISTRY_URL", "http://node-registry:8003"),
        metadata_service_url=os.getenv("METADATA_SERVICE_URL", "http://metadata:8002"),
        default_replication_factor=int(os.getenv("REPLICATION_FACTOR", "2")),
        http_timeout_seconds=float(os.getenv("HTTP_TIMEOUT_SECONDS", "5")),
        worker_interval_seconds=float(os.getenv("WORKER_INTERVAL_SECONDS", "2")),
        task_max_attempts=int(os.getenv("TASK_MAX_ATTEMPTS", "5")),
        task_in_progress_timeout_seconds=float(
            os.getenv("TASK_IN_PROGRESS_TIMEOUT_SECONDS", "60")
        ),
        enable_background_worker=(
            os.getenv("ENABLE_BACKGROUND_WORKER", "true").lower() == "true"
        ),
    )
