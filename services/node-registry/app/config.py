"""Configuration for Node Registry Service."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    service_name: str = "node-registry"
    version: str = "0.2.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./node_registry.db")
    internal_service_token: str = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    replication_service_url: str = os.getenv("REPLICATION_SERVICE_URL", "http://replication:8004")
    node_down_timeout_seconds: float = float(os.getenv("NODE_DOWN_TIMEOUT_SECONDS", "15"))
    failure_check_interval_seconds: float = float(os.getenv("FAILURE_CHECK_INTERVAL_SECONDS", "5"))
    notify_timeout_seconds: float = float(os.getenv("NOTIFY_TIMEOUT_SECONDS", "3"))
    enable_background_detector: bool = (
        os.getenv("ENABLE_BACKGROUND_DETECTOR", "true").lower() == "true"
    )


def load_settings() -> Settings:
    return Settings(
        service_name="node-registry",
        version="0.2.0",
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./node_registry.db"),
        internal_service_token=os.getenv("INTERNAL_SERVICE_TOKEN", ""),
        replication_service_url=os.getenv("REPLICATION_SERVICE_URL", "http://replication:8004"),
        node_down_timeout_seconds=float(os.getenv("NODE_DOWN_TIMEOUT_SECONDS", "15")),
        failure_check_interval_seconds=float(os.getenv("FAILURE_CHECK_INTERVAL_SECONDS", "5")),
        notify_timeout_seconds=float(os.getenv("NOTIFY_TIMEOUT_SECONDS", "3")),
        enable_background_detector=(
            os.getenv("ENABLE_BACKGROUND_DETECTOR", "true").lower() == "true"
        ),
    )
