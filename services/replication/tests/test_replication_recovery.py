"""Unit tests for Replication recovery, retries, and integrity check (T7)."""

from __future__ import annotations

import hashlib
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


def test_node_down_recovery_retries_and_updates_metadata(tmp_path: Path):
    chunk_data = b"important replicated payload"
    chunk_hash = hashlib.sha256(chunk_data).hexdigest()

    storage: dict[str, dict[str, bytes]] = {
        "http://storage-0:8005": {"c-10": chunk_data},
        "http://storage-1:8005": {"c-10": chunk_data},
        "http://storage-2:8005": {},
    }
    replicas_state: dict[int, set[str]] = {10: {"storage-0", "storage-1"}}
    up_nodes = [
        {"name": "storage-0", "base_url": "http://storage-0:8005", "used_bytes": len(chunk_data)},
        {"name": "storage-2", "base_url": "http://storage-2:8005", "used_bytes": 0},
    ]
    put_attempts = {"count": 0, "fail_first": True}

    def get_node_chunks(node_id: str):
        return [
            {
                "chunk_id": cid,
                "object_key": f"c-{cid}",
                "file_id": 1,
                "hash": chunk_hash,
                "size": len(chunk_data),
                "replicas": sorted(nodes),
            }
            for cid, nodes in replicas_state.items()
            if node_id in nodes
        ]

    def put_obj(url: str, key: str, data: bytes, _digest: str) -> bool:
        put_attempts["count"] += 1
        if put_attempts["fail_first"]:
            put_attempts["fail_first"] = False
            return False
        storage[url][key] = data
        return True

    def update_replicas(cid: int, add_nodes: list[str], remove_nodes: list[str]) -> bool:
        current = replicas_state.setdefault(cid, set())
        current.difference_update(remove_nodes)
        current.update(add_nodes)
        return True

    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'rep_rec.db'}",
        internal_service_token=TOKEN,
        default_replication_factor=2,
        task_max_attempts=3,
        enable_background_worker=False,
    )
    app = create_app(
        cfg,
        fetch_up_nodes_fn=lambda: up_nodes,
        get_node_chunks_fn=get_node_chunks,
        update_replicas_fn=update_replicas,
        get_object_fn=lambda url, key: storage[url].get(key),
        put_object_fn=put_obj,
    )
    with TestClient(app) as client:
        # Calling node-down twice must be idempotent (only 1 task created)
        r1 = client.post("/replication/node-down", json={"node_id": "storage-1"}, headers=HEADERS)
        assert r1.status_code == 200
        assert r1.json()["data"]["tasks_created"] == 1

        r2 = client.post("/replication/node-down", json={"node_id": "storage-1"}, headers=HEADERS)
        assert r2.status_code == 200
        assert r2.json()["data"]["tasks_created"] == 0
        assert r2.json()["data"]["skipped"] == 1

        # First worker cycle fails -> task stays PENDING with attempts=1
        s1 = app.state.run_worker_once()
        assert s1["retried"] == 1
        tasks = client.get("/replication/tasks?status=PENDING", headers=HEADERS).json()["data"]
        assert tasks["count"] == 1
        assert tasks["tasks"][0]["attempts"] == 1

        # Second worker cycle succeeds -> storage-2 gets the chunk & metadata updated
        s2 = app.state.run_worker_once()
        assert s2["completed"] == 1
        assert storage["http://storage-2:8005"]["c-10"] == chunk_data
        assert replicas_state[10] == {"storage-0", "storage-2"}


def test_integrity_check_detects_corruption_and_queues_repair(tmp_path: Path):
    good_data = b"verified chunk content"
    good_hash = hashlib.sha256(good_data).hexdigest()

    storage: dict[str, dict[str, bytes]] = {
        "http://storage-0:8005": {"c-5": good_data},
        "http://storage-1:8005": {"c-5": b"CORRUPTED!!!"},
        "http://storage-2:8005": {},
    }
    replicas_state: dict[int, set[str]] = {5: {"storage-0", "storage-1"}}
    up_nodes = [
        {"name": "storage-0", "base_url": "http://storage-0:8005", "used_bytes": len(good_data)},
        {"name": "storage-1", "base_url": "http://storage-1:8005", "used_bytes": len(good_data)},
        {"name": "storage-2", "base_url": "http://storage-2:8005", "used_bytes": 0},
    ]

    def all_chunks():
        return [
            {
                "chunk_id": 5,
                "object_key": "c-5",
                "file_id": 1,
                "hash": good_hash,
                "size": len(good_data),
                "replicas": sorted(replicas_state[5]),
            }
        ]

    def update_replicas(cid: int, add_nodes: list[str], remove_nodes: list[str]) -> bool:
        replicas_state[cid].difference_update(remove_nodes)
        replicas_state[cid].update(add_nodes)
        return True

    cfg = Settings(
        database_url=f"sqlite:///{tmp_path / 'rep_int.db'}",
        internal_service_token=TOKEN,
        default_replication_factor=2,
        enable_background_worker=False,
    )
    app = create_app(
        cfg,
        fetch_up_nodes_fn=lambda: up_nodes,
        get_all_chunks_fn=all_chunks,
        update_replicas_fn=update_replicas,
        get_object_fn=lambda url, key: storage[url].get(key),
        put_object_fn=lambda url, key, d, _h: (storage[url].__setitem__(key, d) is None),
    )
    with TestClient(app) as client:
        res = client.post("/integrity/check", json={"auto_repair": True}, headers=HEADERS)
        assert res.status_code == 200
        body = res.json()["data"]
        assert body["checked_chunks"] == 1
        assert body["corrupt_replicas"] == 1
        assert body["under_replicated_chunks"] == 1
        assert body["repair_tasks_created"] == 1

        app.state.run_worker_once()
        assert storage["http://storage-2:8005"]["c-5"] == good_data
        assert replicas_state[5] == {"storage-0", "storage-2"}
