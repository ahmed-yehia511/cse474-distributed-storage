# CSE474 Distributed File Storage

A production-style, simplified cloud object storage system built from **5 independent FastAPI microservices** (with **3 Storage Node instances**), chunk-based replication, automatic failure detection and recovery, chaos engineering, observability, Docker Compose, Kubernetes (Minikube) manifests, and a GitHub Actions CI/CD pipeline.

## Architecture Summary

| Service | Port | Responsibility | Database |
| :--- | :--- | :--- | :--- |
| **Auth** (`services/auth`) | `8001` | Registration, login, refresh token rotation, JWT verification | PostgreSQL `auth_db` (`auth_user`) |
| **Metadata** (`services/metadata`) | `8002` | Chunking (1 MB), SHA-256 hashing, upload/download orchestration, owner isolation | PostgreSQL `metadata_db` (`metadata_user`) |
| **Node Registry** (`services/node-registry`) | `8003` | Idempotent registration, heartbeats (5 s), failure detection (15 s) with retry | PostgreSQL `registry_db` (`registry_user`) |
| **Replication** (`services/replication`) | `8004` | Balanced placement planning, node-down recovery worker, integrity checker | PostgreSQL `replication_db` (`replication_user`) |
| **Storage Node** (`services/storage-node`) | `8005` | Atomic chunk storage, SHA-256 check, heartbeat, chaos latency/error injection | Per-node SQLite on volume |

> **Resource trade-off note:** One PostgreSQL container hosts 4 isolated databases and 4 dedicated users with `REVOKE ALL FROM PUBLIC` (no cross-access) to stay within the 8 GB RAM / 5 GB WSL2 budget. Each Storage Node uses its own SQLite database and persistent volume.

## Quick Start (Local Python — No Docker Required)

```powershell
# 1. Create venv and install deps (already set up in .venv if run locally)
.\.venv\Scripts\python.exe -m venv .venv
.\.venv\Scripts\pip.exe install fastapi==0.127.1 uvicorn==0.40.0 pydantic==2.12.5 `
  SQLAlchemy==2.0.45 psycopg2-binary==2.9.11 python-multipart==0.0.21 `
  pytest ruff httpx bcrypt==5.1.0 PyJWT==2.15.1

# 2. Check template sync & lint
.\.venv\Scripts\python.exe scripts/sync_common.py --check
.\.venv\Scripts\ruff.exe check services templates scripts tests

# 3. Run unit tests for each independent service
foreach ($s in @('auth','node-registry','storage-node','replication','metadata')) {
  .\.venv\Scripts\pytest.exe "services/$s/tests" -v
}

# 4. Run full live 7-process E2E test (upload 3MB -> kill node -> auto re-replicate -> integrity -> chaos)
.\.venv\Scripts\python.exe tests/e2e_test.py --local
```

## Quick Start (Docker Compose)

> **RAM rule:** Do not run Docker Compose and Minikube at the same time on an 8 GB machine.

```powershell
Copy-Item .env.example .env
# Edit .env with strong random passwords/secrets (never commit .env!)
docker compose up --build -d
docker compose ps
# Run E2E against Compose URLs? See docs/DEMO.md
docker compose down
```

## Quick Start (Kubernetes / Minikube)

```powershell
minikube start --memory=4096 --cpus=2
kubectl apply -f k8s/namespace.yaml
# Create local secret.yaml copies from each secret.example.yaml (git-ignored) and apply them
kubectl apply -f k8s/postgres/
kubectl apply -f k8s/auth/ -f k8s/node-registry/ -f k8s/replication/ -f k8s/metadata/
kubectl apply -f k8s/storage-node/ -f k8s/observability/
kubectl -n cse474-dfs get pods -o wide
```

## Documentation

- [API Reference](docs/API.md)
- [System Architecture, Collaboration & Deployment Diagrams](docs/ARCHITECTURE.md)
- [Per-Service ERDs & Sequence Diagrams](docs/SERVICES.md)
- [Demo Script & Spec Audit](docs/DEMO.md)
- [Egyptian Arabic Explanation & Defense Q&A](docs/EXPLAIN.md)
