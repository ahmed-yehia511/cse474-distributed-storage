"""Unit and API tests for Metadata Service (T6)."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

for mod_name in list(sys.modules):
    if mod_name == "app" or mod_name.startswith("app."):
        del sys.modules[mod_name]

from app.common import AppError  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

TOKEN = "test-service-token"
INT_HEADERS = {"X-Service-Token": TOKEN}
USERS = {
    "Bearer user1": {"valid": True, "user_id": 1, "email": "u1@mail.com", "role": "user"},
    "Bearer user2": {"valid": True, "user_id": 2, "email": "u2@mail.com", "role": "user"},
}


@pytest.fixture()
def meta_env(tmp_path: Path):
    storage: dict[str, dict[str, bytes]] = {
        "http://storage-0:8005": {},
        "http://storage-1:8005": {},
        "http://storage-2:8005": {},
    }
    rr = {"idx": 0}
    fail_node = {"url": None}

    def verify_jwt(auth: str | None, _rid: str) -> dict:
        if auth in USERS:
            return USERS[auth]
        raise AppError("UNAUTHORIZED", "bad token", 401)

    def plan_fn(_chunk_id: int, _size: int, _rid: str):
        nodes = [
            ("storage-0", "http://storage-0:8005"),
            ("storage-1", "http://storage-1:8005"),
            ("storage-2", "http://storage-2:8005"),
        ]
        i = rr["idx"] % 3
        rr["idx"] += 1
        return [nodes[i], nodes[(i + 1) % 3]]

    def list_up(_rid: str):
        return {
            "storage-0": "http://storage-0:8005",
            "storage-1": "http://storage-1:8005",
            "storage-2": "http://storage-2:8005",
        }

    def put_obj(url: str, key: str, data: bytes, _digest: str, _rid: str) -> bool:
        if url == fail_node["url"]:
            return False
        storage[url][key] = data
        return True

    def get_obj(url: str, key: str, _rid: str) -> bytes | None:
        return storage[url].get(key)

    def del_obj(url: str, key: str, _rid: str) -> bool:
        storage[url].pop(key, None)
        return True

    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'meta.db'}",
        internal_service_token=TOKEN,
        chunk_size_bytes=1024 * 1024,
        replication_factor=2,
    )
    app = create_app(
        cfg,
        verify_jwt_fn=verify_jwt,
        plan_fn=plan_fn,
        list_up_nodes_fn=list_up,
        put_object_fn=put_obj,
        get_object_fn=get_obj,
        delete_object_fn=del_obj,
    )
    with TestClient(app) as client:
        yield client, storage, fail_node


def test_upload_3mb_file_download_hashes_match_and_owner_isolation(meta_env):
    client, storage, _ = meta_env
    payload = os.urandom(3 * 1024 * 1024)
    expected_sha = hashlib.sha256(payload).hexdigest()

    up = client.post(
        "/files",
        files={"file": ("big.bin", payload, "application/octet-stream")},
        headers={"Authorization": "Bearer user1"},
    )
    assert up.status_code == 201
    data = up.json()["data"]
    assert data["chunks"] == 3
    assert data["replication_factor"] == 2
    assert data["status"] == "AVAILABLE"
    file_id = data["file_id"]

    # Every chunk has exactly 2 replicas
    meta = client.get(f"/files/{file_id}", headers={"Authorization": "Bearer user1"})
    assert meta.status_code == 200
    chunks = meta.json()["data"]["chunks"]
    assert len(chunks) == 3
    for ch in chunks:
        assert len(ch["replicas"]) == 2

    # User 2 cannot see or download User 1's file
    assert (
        client.get("/files", headers={"Authorization": "Bearer user2"}).json()["data"]["count"] == 0
    )
    r_get = client.get(f"/files/{file_id}", headers={"Authorization": "Bearer user2"})
    assert r_get.status_code == 404
    assert (
        client.get(
            f"/files/{file_id}/download", headers={"Authorization": "Bearer user2"}
        ).status_code
        == 404
    )

    # Corrupt first replica of chunk 0 -> download falls back to second replica cleanly!
    first_chunk = chunks[0]
    bad_node_url = f"http://{first_chunk['replicas'][0]}:8005"
    storage[bad_node_url][first_chunk["object_key"]] = b"CORRUPTED"

    dl = client.get(f"/files/{file_id}/download", headers={"Authorization": "Bearer user1"})
    assert dl.status_code == 200
    assert dl.content == payload
    assert hashlib.sha256(dl.content).hexdigest() == expected_sha
    assert dl.headers["x-file-sha256"] == expected_sha

    # Delete removes file and chunk objects
    assert (
        client.delete(f"/files/{file_id}", headers={"Authorization": "Bearer user1"}).status_code
        == 200
    )
    assert all(len(bucket) == 0 for bucket in storage.values())


def test_upload_fails_if_replication_factor_not_met(meta_env):
    client, storage, fail_node = meta_env
    fail_node["url"] = "http://storage-0:8005"

    up = client.post(
        "/files",
        files={"file": ("small.bin", b"abcdef", "application/octet-stream")},
        headers={"Authorization": "Bearer user1"},
    )
    assert up.status_code == 503
    assert up.json()["error"]["code"] == "REPLICATION_WRITE_FAILED"
    # Written partial copy should have been cleaned up
    assert all(len(bucket) == 0 for bucket in storage.values())


def test_chunk_replica_internal_endpoints(meta_env):
    client, _, _ = meta_env
    up = client.post(
        "/files",
        files={"file": ("note.txt", b"hello world", "text/plain")},
        headers={"Authorization": "Bearer user1"},
    )
    fid = up.json()["data"]["file_id"]
    file_meta = client.get(f"/files/{fid}", headers={"Authorization": "Bearer user1"}).json()
    chunk_id = file_meta["data"]["chunks"][0]["chunk_id"]

    assert client.get(f"/chunks/{chunk_id}/replicas").status_code == 401

    get_r = client.get(f"/chunks/{chunk_id}/replicas", headers=INT_HEADERS)
    assert get_r.status_code == 200
    assert len(get_r.json()["data"]["replicas"]) == 2

    upd = client.put(
        f"/chunks/{chunk_id}/replicas",
        json={"node_ids": ["storage-1", "storage-2"]},
        headers=INT_HEADERS,
    )
    assert upd.status_code == 200
    assert upd.json()["data"]["replicas"] == ["storage-1", "storage-2"]


def test_upload_file_does_not_block_event_loop(tmp_path: Path):
    import asyncio
    import threading
    import time

    import httpx

    upload_started = threading.Event()
    storage: dict[str, dict[str, bytes]] = {
        "http://storage-0:8005": {},
        "http://storage-1:8005": {},
    }

    def slow_put(url: str, key: str, data: bytes, _digest: str, _rid: str) -> bool:
        upload_started.set()
        time.sleep(0.35)
        storage[url][key] = data
        return True

    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'meta_async.db'}",
        internal_service_token=TOKEN,
        chunk_size_bytes=1024 * 1024,
        replication_factor=2,
    )
    app = create_app(
        cfg,
        verify_jwt_fn=lambda auth, _rid: USERS[auth],
        plan_fn=lambda _cid, _size, _rid: [
            ("storage-0", "http://storage-0:8005"),
            ("storage-1", "http://storage-1:8005"),
        ],
        list_up_nodes_fn=lambda _rid: {
            "storage-0": "http://storage-0:8005",
            "storage-1": "http://storage-1:8005",
        },
        put_object_fn=slow_put,
        get_object_fn=lambda url, key, _rid: storage[url].get(key),
        delete_object_fn=lambda url, key, _rid: (storage[url].pop(key, None) is not None),
    )

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                upload_task = asyncio.create_task(
                    client.post(
                        "/files",
                        files={"file": ("slow.bin", b"data", "application/octet-stream")},
                        headers={"Authorization": "Bearer user1"},
                    )
                )
                # Wait until the blocking sleep is actually running
                assert await asyncio.to_thread(upload_started.wait, 2.0)
                t0 = time.perf_counter()
                health = await client.get("/health")
                health_elapsed = time.perf_counter() - t0
                assert health.status_code == 200
                # If upload_file blocked the event loop, /health would wait >= 0.35s
                assert health_elapsed < 0.25, f"/health blocked for {health_elapsed:.3f}s"

                up_resp = await upload_task
                assert up_resp.status_code == 201
                assert up_resp.json()["data"]["status"] == "AVAILABLE"

    asyncio.run(scenario())


def test_startup_fails_without_service_token(tmp_path: Path):
    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'meta_bad.db'}",
        internal_service_token="",
    )
    app = create_app(cfg)
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_TOKEN"):
        with TestClient(app):
            pass
