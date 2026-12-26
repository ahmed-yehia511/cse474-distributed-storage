"""Unit tests for Replication Service planning (T5)."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

for mod_name in list(sys.modules):
    if mod_name == "app" or mod_name.startswith("app."):
        del sys.modules[mod_name]

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

TOKEN = "test-service-token"
HEADERS = {"X-Service-Token": TOKEN}


def test_plan_picks_two_least_loaded_distinct_nodes(tmp_path: Path):
    nodes = [
        {"name": "storage-0", "base_url": "http://storage-0:8005", "used_bytes": 5000},
        {"name": "storage-1", "base_url": "http://storage-1:8005", "used_bytes": 1000},
        {"name": "storage-2", "base_url": "http://storage-2:8005", "used_bytes": 2000},
        {"name": "storage-1", "base_url": "http://storage-1:8005", "used_bytes": 1000},
    ]
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'rep.db'}",
        internal_service_token=TOKEN,
        default_replication_factor=2,
        enable_background_worker=False,
    )
    app = create_app(cfg, fetch_up_nodes_fn=lambda: nodes)
    with TestClient(app) as client:
        resp = client.post(
            "/replication/plan",
            json={"chunk_id": 21, "size": 1048576},
            headers=HEADERS,
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["chunk_id"] == 21
        assert data["target_nodes"] == ["storage-1", "storage-2"]
        assert len(set(data["target_nodes"])) == 2

        # With exclude_nodes
        resp2 = client.post(
            "/replication/plan",
            json={"chunk_id": 22, "size": 1024, "exclude_nodes": ["storage-1"]},
            headers=HEADERS,
        )
        assert resp2.status_code == 200
        assert resp2.json()["data"]["target_nodes"] == ["storage-2", "storage-0"]


def test_plan_fails_when_fewer_than_two_up_nodes(tmp_path: Path):
    nodes = [{"name": "storage-0", "base_url": "http://storage-0:8005", "used_bytes": 0}]
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'rep2.db'}",
        internal_service_token=TOKEN,
        default_replication_factor=2,
        enable_background_worker=False,
    )
    app = create_app(cfg, fetch_up_nodes_fn=lambda: nodes)
    with TestClient(app) as client:
        resp = client.post(
            "/replication/plan",
            json={"chunk_id": 99, "size": 1048576},
            headers=HEADERS,
        )
        assert resp.status_code == 503
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "INSUFFICIENT_STORAGE_NODES"
        assert body["error"]["details"] == {"required": 2, "available": 1}


def test_plan_requires_service_token(tmp_path: Path):
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'rep3.db'}",
        internal_service_token=TOKEN,
        enable_background_worker=False,
    )
    app = create_app(cfg, fetch_up_nodes_fn=lambda: [])
    with TestClient(app) as client:
        resp = client.post("/replication/plan", json={"chunk_id": 1, "size": 10})
        assert resp.status_code == 401


def test_startup_fails_without_service_token(tmp_path: Path):
    import pytest

    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'rep_bad.db'}",
        internal_service_token="",
        enable_background_worker=False,
    )
    app = create_app(cfg)
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_TOKEN"):
        with TestClient(app):
            pass
