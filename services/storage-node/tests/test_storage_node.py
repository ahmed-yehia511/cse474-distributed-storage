"""Unit and API tests for Storage Node Service (T4)."""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import pytest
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


@pytest.fixture()
def storage_client(tmp_path: Path):
    cfg = Settings(
        data_dir=str(tmp_path / "node_data"),
        node_name="storage-0",
        node_base_url="http://storage-0:8005",
        internal_service_token=TOKEN,
        enable_registry_sync=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        yield client, app


def test_put_get_delete_and_hash_verification(storage_client):
    client, app = storage_client
    payload = b"hello distributed storage world" * 100
    digest = hashlib.sha256(payload).hexdigest()

    # Wrong hash rejected
    bad = client.put(
        "/objects/chunk-1",
        content=payload,
        headers={**HEADERS, "X-Chunk-SHA256": "0" * 64},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "HASH_MISMATCH"

    # Valid put
    put_resp = client.put(
        "/objects/chunk-1",
        content=payload,
        headers={**HEADERS, "X-Chunk-SHA256": digest},
    )
    assert put_resp.status_code == 201
    assert put_resp.json()["data"]["hash"] == digest
    assert put_resp.json()["data"]["size"] == len(payload)

    # Read back
    get_resp = client.get("/objects/chunk-1", headers=HEADERS)
    assert get_resp.status_code == 200
    assert get_resp.content == payload
    assert get_resp.headers["x-chunk-sha256"] == digest

    # Corrupt file on disk -> GET detects corruption
    chunk_file = app.state.objects_dir / "chunk-1"
    chunk_file.write_bytes(b"corrupted!")
    corrupt_resp = client.get("/objects/chunk-1", headers=HEADERS)
    assert corrupt_resp.status_code == 500
    assert corrupt_resp.json()["error"]["code"] == "CORRUPT_OBJECT"

    # Delete removes object cleanly
    del_resp = client.delete("/objects/chunk-1", headers=HEADERS)
    assert del_resp.status_code == 200
    assert del_resp.json()["data"]["deleted"] is True

    missing = client.get("/objects/chunk-1", headers=HEADERS)
    assert missing.status_code == 404


def test_chaos_latency_and_error_rate_do_not_affect_probes(storage_client):
    client, _ = storage_client
    data = b"chaos test bytes"
    client.put("/objects/c1", content=data, headers=HEADERS)

    # Inject latency + 100% error rate
    r_lat = client.post("/chaos/latency", json={"latency_ms": 150}, headers=HEADERS)
    assert r_lat.status_code == 200
    r_err = client.post("/chaos/error-rate", json={"error_rate": 1.0}, headers=HEADERS)
    assert r_err.status_code == 200

    # Health, ready, metrics MUST stay fast and 200
    t0 = time.perf_counter()
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert "storage_node_chaos_error_rate" in metrics_resp.text
    assert (time.perf_counter() - t0) < 0.15

    # Object endpoint experiences latency + error
    t1 = time.perf_counter()
    err_resp = client.get("/objects/c1", headers=HEADERS)
    elapsed = time.perf_counter() - t1
    assert err_resp.status_code == 503
    assert err_resp.json()["error"]["code"] == "CHAOS_INJECTED_ERROR"
    assert elapsed >= 0.12

    # Clear chaos -> object endpoint works normally again
    assert client.delete("/chaos", headers=HEADERS).status_code == 200
    ok_resp = client.get("/objects/c1", headers=HEADERS)
    assert ok_resp.status_code == 200
    assert ok_resp.content == data


def test_startup_fails_without_service_token(tmp_path: Path):
    cfg = Settings(
        data_dir=str(tmp_path / "bad_node"),
        node_name="storage-0",
        internal_service_token="",
        enable_registry_sync=False,
    )
    app = create_app(cfg)
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_TOKEN"):
        with TestClient(app):
            pass
