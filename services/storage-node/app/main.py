"""Storage Node Service entrypoint (skeleton)."""

from __future__ import annotations

import os

from app.common import create_service_app

SERVICE_NAME = "storage-node"
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")


def _check_config() -> tuple[bool, str]:
    return True, "skeleton-ready"


app = create_service_app(
    service_name=SERVICE_NAME,
    version="0.1.0",
    log_level=LOG_LEVEL,
    readiness_checks={"config": _check_config},
)
