"""End-to-end test for CSE474 Distributed File Storage.

Runs full upload -> distribution -> download -> node failure -> auto re-replication ->
integrity check -> chaos verification against either:
  1) Running Compose / K8s endpoints (default), or
  2) A freshly spawned local 7-process cluster (`--local`, zero Docker needed).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def wait_ready(url: str, timeout_s: float = 20.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = httpx.get(f"{url}/ready", timeout=1.5)
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise TimeoutError(f"Service at {url} did not become ready within {timeout_s}s")


def start_local_cluster(tmp_dir: Path, service_token: str) -> dict[str, subprocess.Popen]:
    py = sys.executable
    common_env = os.environ.copy()
    common_env["INTERNAL_SERVICE_TOKEN"] = service_token
    common_env["JWT_SECRET"] = "e2e-test-jwt-secret-key-at-least-32-bytes"
    common_env["BCRYPT_ROUNDS"] = "4"

    procs: dict[str, subprocess.Popen] = {}

    def spawn(name: str, cwd: str, port: int, extra_env: dict[str, str]) -> None:
        env = common_env.copy()
        env.update(extra_env)
        procs[name] = subprocess.Popen(
            [
                py,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            cwd=str(ROOT / cwd),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    spawn(
        "auth",
        "services/auth",
        18001,
        {"DATABASE_URL": f"sqlite:///{tmp_dir / 'auth.db'}"},
    )
    spawn(
        "node-registry",
        "services/node-registry",
        18003,
        {
            "DATABASE_URL": f"sqlite:///{tmp_dir / 'registry.db'}",
            "REPLICATION_SERVICE_URL": "http://127.0.0.1:18004",
            "NODE_DOWN_TIMEOUT_SECONDS": "3",
            "FAILURE_CHECK_INTERVAL_SECONDS": "1",
        },
    )
    spawn(
        "replication",
        "services/replication",
        18004,
        {
            "DATABASE_URL": f"sqlite:///{tmp_dir / 'replication.db'}",
            "NODE_REGISTRY_URL": "http://127.0.0.1:18003",
            "METADATA_SERVICE_URL": "http://127.0.0.1:18002",
            "WORKER_INTERVAL_SECONDS": "0.5",
            "REPLICATION_FACTOR": "2",
        },
    )
    spawn(
        "metadata",
        "services/metadata",
        18002,
        {
            "DATABASE_URL": f"sqlite:///{tmp_dir / 'metadata.db'}",
            "AUTH_SERVICE_URL": "http://127.0.0.1:18001",
            "NODE_REGISTRY_URL": "http://127.0.0.1:18003",
            "REPLICATION_SERVICE_URL": "http://127.0.0.1:18004",
            "CHUNK_SIZE_BYTES": str(1024 * 1024),
            "REPLICATION_FACTOR": "2",
        },
    )
    for idx, port in enumerate((18005, 18006, 18007)):
        node_name = f"storage-{idx}"
        spawn(
            node_name,
            "services/storage-node",
            port,
            {
                "NODE_NAME": node_name,
                "NODE_BASE_URL": f"http://127.0.0.1:{port}",
                "NODE_REGISTRY_URL": "http://127.0.0.1:18003",
                "DATA_DIR": str(tmp_dir / node_name),
                "HEARTBEAT_INTERVAL_SECONDS": "1",
            },
        )
    return procs


def stop_cluster(procs: dict[str, subprocess.Popen]) -> None:
    for proc in procs.values():
        if proc.poll() is None:
            proc.terminate()
    for proc in procs.values():
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def run_e2e(
    *,
    auth_url: str,
    meta_url: str,
    reg_url: str,
    rep_url: str,
    storage_urls: dict[str, str],
    service_token: str,
    procs: dict[str, subprocess.Popen] | None = None,
) -> None:
    svc_headers = {"X-Service-Token": service_token}

    print("[1/7] Waiting for all services to become ready...")
    for url in [auth_url, meta_url, reg_url, rep_url, *storage_urls.values()]:
        wait_ready(url)

    # Wait until all 3 storage nodes appear UP in registry
    deadline = time.time() + 15.0
    while time.time() < deadline:
        nodes = httpx.get(f"{reg_url}/nodes?status=UP", headers=svc_headers, timeout=3).json()[
            "data"
        ]["nodes"]
        if len(nodes) >= 3:
            break
        time.sleep(0.4)
    assert len(nodes) == 3, f"Expected 3 UP nodes, got {len(nodes)}"
    print("      UP nodes:", [n["name"] for n in nodes])

    print("[2/7] Registering user and logging in...")
    email = f"e2e-{int(time.time() * 1000)}@mail.com"
    reg_resp = httpx.post(
        f"{auth_url}/auth/register",
        json={"name": "E2E Tester", "email": email, "password": "StrongPassword123"},
        timeout=5,
    )
    assert reg_resp.status_code == 201, reg_resp.text
    token = reg_resp.json()["data"]["token"]
    user_headers = {"Authorization": f"Bearer {token}"}

    print("[3/7] Uploading 3 MB file...")
    payload = os.urandom(3 * 1024 * 1024)
    expected_sha = hashlib.sha256(payload).hexdigest()
    up_resp = httpx.post(
        f"{meta_url}/files",
        files={"file": ("e2e-3mb.bin", payload, "application/octet-stream")},
        headers=user_headers,
        timeout=30,
    )
    assert up_resp.status_code == 201, up_resp.text
    up_data = up_resp.json()["data"]
    assert up_data["status"] == "AVAILABLE"
    assert up_data["chunks"] == 3
    file_id = up_data["file_id"]

    meta = httpx.get(f"{meta_url}/files/{file_id}", headers=user_headers, timeout=5).json()["data"]
    dist = {ch["chunk_id"]: ch["replicas"] for ch in meta["chunks"]}
    print("      Initial chunk distribution:", dist)
    assert all(len(v) == 2 for v in dist.values())

    print("[4/7] Downloading file and verifying SHA-256...")
    dl1 = httpx.get(f"{meta_url}/files/{file_id}/download", headers=user_headers, timeout=30)
    assert dl1.status_code == 200
    assert hashlib.sha256(dl1.content).hexdigest() == expected_sha
    print("      Download #1 SHA-256 verified:", expected_sha[:16], "...")

    # Pick a storage node that definitely holds at least one chunk
    victim_node = meta["chunks"][0]["replicas"][0]
    print(f"[5/7] Simulating node failure: stopping {victim_node}...")
    if procs is not None and victim_node in procs:
        procs[victim_node].terminate()
        procs[victim_node].wait(timeout=5)
    else:
        raise RuntimeError(
            "Remote failure injection requires manually stopping the container/pod "
            f"for {victim_node}."
        )

    # Wait for Node Registry failure detector + Replication worker to heal every chunk
    deadline = time.time() + 25.0
    healed = False
    while time.time() < deadline:
        meta_now = httpx.get(f"{meta_url}/files/{file_id}", headers=user_headers, timeout=5).json()[
            "data"
        ]
        if all(
            len(ch["replicas"]) == 2 and victim_node not in ch["replicas"]
            for ch in meta_now["chunks"]
        ):
            healed = True
            break
        time.sleep(0.5)
    assert healed, f"Chunks did not finish re-replicating in time: {meta_now['chunks']}"
    new_dist = {ch["chunk_id"]: ch["replicas"] for ch in meta_now["chunks"]}
    print(f"      Re-replicated distribution (without {victim_node}):", new_dist)

    print("[6/7] Downloading after node failure + running integrity check...")
    dl2 = httpx.get(f"{meta_url}/files/{file_id}/download", headers=user_headers, timeout=30)
    assert dl2.status_code == 200
    assert hashlib.sha256(dl2.content).hexdigest() == expected_sha
    ic = httpx.post(
        f"{rep_url}/integrity/check",
        json={"auto_repair": False},
        headers=svc_headers,
        timeout=15,
    )
    assert ic.status_code == 200, ic.text
    ic_data = ic.json()["data"]
    assert ic_data["healthy_chunks"] == 3, ic_data
    assert ic_data["under_replicated_chunks"] == 0, ic_data
    print("      Integrity check passed:", ic_data)

    # Verify chaos injection on a surviving storage node doesn't break probes
    survivor = next(n for n in storage_urls if n != victim_node)
    s_url = storage_urls[survivor]
    print(f"[7/7] Verifying chaos injection & probe isolation on {survivor}...")
    assert (
        httpx.post(f"{s_url}/chaos/error-rate", json={"error_rate": 1.0}, headers=svc_headers)
        .status_code
        == 200
    )
    assert httpx.get(f"{s_url}/health").status_code == 200
    assert httpx.get(f"{s_url}/ready").status_code == 200
    assert httpx.get(f"{s_url}/metrics").status_code == 200
    sample_key = meta_now["chunks"][0]["object_key"]
    assert httpx.get(f"{s_url}/objects/{sample_key}", headers=svc_headers).status_code == 503
    assert httpx.delete(f"{s_url}/chaos", headers=svc_headers).status_code == 200
    print("ALL END-TO-END CHECKS PASSED!")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true", help="Spawn local 7-process cluster")
    args = parser.parse_args()

    token = os.getenv("INTERNAL_SERVICE_TOKEN", "e2e-internal-service-token")
    if args.local:
        tmp_dir = Path(tempfile.mkdtemp(prefix="cse474_e2e_"))
        procs = start_local_cluster(tmp_dir, token)
        try:
            run_e2e(
                auth_url="http://127.0.0.1:18001",
                meta_url="http://127.0.0.1:18002",
                reg_url="http://127.0.0.1:18003",
                rep_url="http://127.0.0.1:18004",
                storage_urls={
                    "storage-0": "http://127.0.0.1:18005",
                    "storage-1": "http://127.0.0.1:18006",
                    "storage-2": "http://127.0.0.1:18007",
                },
                service_token=token,
                procs=procs,
            )
        finally:
            stop_cluster(procs)
            shutil.rmtree(tmp_dir, ignore_errors=True)
    else:
        run_e2e(
            auth_url=os.getenv("AUTH_URL", "http://127.0.0.1:8001"),
            meta_url=os.getenv("META_URL", "http://127.0.0.1:8002"),
            reg_url=os.getenv("REG_URL", "http://127.0.0.1:8003"),
            rep_url=os.getenv("REP_URL", "http://127.0.0.1:8004"),
            storage_urls={
                "storage-0": "http://127.0.0.1:8005",
                "storage-1": "http://127.0.0.1:8006",
                "storage-2": "http://127.0.0.1:8007",
            },
            service_token=token,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
