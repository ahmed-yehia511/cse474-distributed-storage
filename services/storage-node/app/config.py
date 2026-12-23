"""Configuration for Storage Node Service."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    service_name: str = "storage-node"
    version: str = "0.2.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    data_dir: str = os.getenv("DATA_DIR", "./data")
    sqlite_path: str = os.getenv("SQLITE_PATH", "")
    node_name: str = os.getenv("NODE_NAME", os.getenv("HOSTNAME", "storage-0"))
    node_base_url: str = os.getenv("NODE_BASE_URL", "http://storage-0:8005")
    node_registry_url: str = os.getenv("NODE_REGISTRY_URL", "http://node-registry:8003")
    heartbeat_interval_seconds: float = float(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "5"))
    internal_service_token: str = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    enable_registry_sync: bool = os.getenv("ENABLE_REGISTRY_SYNC", "true").lower() == "true"
    registry_timeout_seconds: float = float(os.getenv("REGISTRY_TIMEOUT_SECONDS", "3"))

    @property
    def resolved_sqlite_path(self) -> str:
        if self.sqlite_path:
            return self.sqlite_path
        return os.path.join(self.data_dir, f"{self.node_name}.db")


def load_settings() -> Settings:
    node_name = os.getenv("NODE_NAME", os.getenv("HOSTNAME", "storage-0"))
    return Settings(
        service_name="storage-node",
        version="0.2.0",
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        data_dir=os.getenv("DATA_DIR", "./data"),
        sqlite_path=os.getenv("SQLITE_PATH", ""),
        node_name=node_name,
        node_base_url=os.getenv("NODE_BASE_URL", f"http://{node_name}:8005"),
        node_registry_url=os.getenv("NODE_REGISTRY_URL", "http://node-registry:8003"),
        heartbeat_interval_seconds=float(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "5")),
        internal_service_token=os.getenv("INTERNAL_SERVICE_TOKEN", ""),
        enable_registry_sync=os.getenv("ENABLE_REGISTRY_SYNC", "true").lower() == "true",
        registry_timeout_seconds=float(os.getenv("REGISTRY_TIMEOUT_SECONDS", "3")),
    )
