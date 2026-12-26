"""Unit and failure-detector tests for Node Registry Service (T3)."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

for mod_name in list(sys.modules):
    if mod_name == "app" or mod_name.startswith("app."):
        del sys.modules[mod_name]

from app.config import Settings  # noqa: E402
from app.db import StorageNodeRecord  # noqa: E402
from app.main import create_app, run_failure_detection_cycle  # noqa: E402

SERVICE_TOKEN = "test-service-token"
HEADERS = {"X-Service-Token": SERVICE_TOKEN}


@pytest.fixture()
def registry_env(tmp_path: Path):
    notifications: list[tuple[str, str]] = []
    should_succeed = {"ok": True}

    def fake_notifier(node_name: str, base_url: str) -> bool:
        notifications.append((node_name, base_url))
        return should_succeed["ok"]

    db_file = tmp_path / "registry.db"
    cfg = Settings(
        database_url=f"sqlite:///{db_file}",
        internal_service_token=SERVICE_TOKEN,
        node_down_timeout_seconds=1.0,
        failure_check_interval_seconds=0.2,
        enable_background_detector=False,
    )
    app = create_app(cfg, notifier=fake_notifier)
    with TestClient(app) as client:
        yield client, app, cfg, notifications, should_succeed, fake_notifier


def test_register_is_idempotent_and_requires_token(registry_env):
    client, _, _, _, _, _ = registry_env

    unauth = client.post(
        "/nodes/register",
        json={"name": "storage-0", "base_url": "http://storage-0:8005"},
    )
    assert unauth.status_code == 401
    assert unauth.json()["error"]["code"] == "UNAUTHORIZED_SERVICE"

    r1 = client.post(
        "/nodes/register",
        json={"name": "storage-0", "base_url": "http://storage-0:8005", "used_bytes": 100},
        headers=HEADERS,
    )
    assert r1.status_code == 201
    node_id = r1.json()["data"]["id"]

    r2 = client.post(
        "/nodes/register",
        json={"name": "storage-0", "base_url": "http://storage-0:8005", "used_bytes": 250},
        headers=HEADERS,
    )
    assert r2.status_code == 200
    assert r2.json()["data"]["id"] == node_id
    assert r2.json()["data"]["used_bytes"] == 250

    listed = client.get("/nodes?status=UP", headers=HEADERS)
    assert listed.status_code == 200
    assert listed.json()["data"]["count"] == 1


def test_silent_node_turns_down_and_retries_notification(registry_env):
    client, app, cfg, notifications, should_succeed, fake_notifier = registry_env

    reg = client.post(
        "/nodes/register",
        json={"name": "storage-1", "base_url": "http://storage-1:8005"},
        headers=HEADERS,
    ).json()["data"]

    # Force last_seen into the past beyond node_down_timeout_seconds.
    with app.state.session_factory() as db:
        node = db.execute(
            select(StorageNodeRecord).where(StorageNodeRecord.id == reg["id"])
        ).scalar_one()
        node.last_seen = datetime.now(UTC) - timedelta(seconds=5)
        db.commit()

    # First attempt: Replication fails -> node marked DOWN, notification stays pending.
    should_succeed["ok"] = False
    res1 = run_failure_detection_cycle(
        engine=app.state.engine,
        session_factory=app.state.session_factory,
        cfg=cfg,
        notifier=fake_notifier,
        logger=app.state.logger,
    )
    assert res1["marked_down"] == ["storage-1"]
    assert res1["failed_notifications"] == ["storage-1"]
    assert len(notifications) == 1

    down_nodes = client.get("/nodes?status=DOWN", headers=HEADERS).json()["data"]["nodes"]
    assert len(down_nodes) == 1
    assert down_nodes[0]["name"] == "storage-1"
    assert down_nodes[0]["notification_pending"] is True

    # Second attempt: Replication recovers -> pending notification succeeds.
    should_succeed["ok"] = True
    res2 = run_failure_detection_cycle(
        engine=app.state.engine,
        session_factory=app.state.session_factory,
        cfg=cfg,
        notifier=fake_notifier,
        logger=app.state.logger,
    )
    assert res2["notified"] == ["storage-1"]
    assert len(notifications) == 2

    # Heartbeat brings the node back UP.
    hb = client.post("/nodes/storage-1/heartbeat", json={"used_bytes": 512}, headers=HEADERS)
    assert hb.status_code == 200
    assert hb.json()["data"]["status"] == "UP"
    assert hb.json()["data"]["used_bytes"] == 512


def test_background_detector_marks_silent_fake_node_down(tmp_path: Path):
    notifications: list[str] = []
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'bg_registry.db'}",
        internal_service_token=SERVICE_TOKEN,
        node_down_timeout_seconds=0.4,
        failure_check_interval_seconds=0.1,
        enable_background_detector=True,
    )
    app = create_app(cfg, notifier=lambda name, _url: (notifications.append(name) is None))
    with TestClient(app) as client:
        client.post(
            "/nodes/register",
            json={"name": "fake-node", "base_url": "http://fake:8005"},
            headers=HEADERS,
        )
        time.sleep(0.8)
        down = client.get("/nodes?status=DOWN", headers=HEADERS).json()["data"]["nodes"]
        assert len(down) == 1
        assert down[0]["name"] == "fake-node"
        assert "fake-node" in notifications

        metrics = client.get("/metrics").text
        assert 'storage_nodes_down{service="node-registry"} 1' in metrics


def test_startup_fails_without_service_token(tmp_path: Path):
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'reg_bad.db'}",
        internal_service_token="",
        enable_background_detector=False,
    )
    app = create_app(cfg)
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_TOKEN"):
        with TestClient(app):
            pass
