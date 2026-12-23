"""Configuration for Metadata Service."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    service_name: str = "metadata"
    version: str = "0.2.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./metadata.db")
    auth_service_url: str = os.getenv("AUTH_SERVICE_URL", "http://auth:8001")
    node_registry_url: str = os.getenv("NODE_REGISTRY_URL", "http://node-registry:8003")
    replication_service_url: str = os.getenv("REPLICATION_SERVICE_URL", "http://replication:8004")
    internal_service_token: str = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    chunk_size_bytes: int = int(os.getenv("CHUNK_SIZE_BYTES", str(1024 * 1024)))
    replication_factor: int = int(os.getenv("REPLICATION_FACTOR", "2"))
    http_timeout_seconds: float = float(os.getenv("HTTP_TIMEOUT_SECONDS", "10"))
    max_upload_bytes: int = int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))


def load_settings() -> Settings:
    return Settings(
        service_name="metadata",
        version="0.2.0",
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./metadata.db"),
        auth_service_url=os.getenv("AUTH_SERVICE_URL", "http://auth:8001"),
        node_registry_url=os.getenv("NODE_REGISTRY_URL", "http://node-registry:8003"),
        replication_service_url=os.getenv("REPLICATION_SERVICE_URL", "http://replication:8004"),
        internal_service_token=os.getenv("INTERNAL_SERVICE_TOKEN", ""),
        chunk_size_bytes=int(os.getenv("CHUNK_SIZE_BYTES", str(1024 * 1024))),
        replication_factor=int(os.getenv("REPLICATION_FACTOR", "2")),
        http_timeout_seconds=float(os.getenv("HTTP_TIMEOUT_SECONDS", "10")),
        max_upload_bytes=int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024))),
    )
