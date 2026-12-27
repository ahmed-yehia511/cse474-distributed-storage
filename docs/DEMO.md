# Final Demonstration Script & Spec Audit

## Part A: Demo Commands (Spec §9)

### Local Live Demo (works immediately with no Docker/Minikube)
```powershell
# Runs all 7 live processes (Auth, Metadata, Node Registry, Replication, 3 Storage Nodes):
# file upload -> chunk distribution -> download -> kill node -> auto re-replication ->
# integrity check -> chaos injection & probe isolation.
.\.venv\Scripts\python.exe tests/e2e_test.py --local
```

### Full Kubernetes (Minikube) Demo (requires Docker + Minikube + kubectl)
> Run Compose **or** Minikube — never both at once on an 8 GB RAM machine.

```powershell
# 0. Start cluster & deploy
minikube start --memory=4096 --cpus=2
kubectl apply -f k8s/namespace.yaml
# (Create local git-ignored secret.yaml from each secret.example.yaml first)
kubectl apply -f k8s/postgres/ -f k8s/auth/ -f k8s/node-registry/ -f k8s/replication/ -f k8s/metadata/ -f k8s/storage-node/ -f k8s/observability/
kubectl -n cse474-dfs get pods -o wide

# Port-forward services in separate terminals (or background jobs)
kubectl -n cse474-dfs port-forward svc/auth 8001:8001
kubectl -n cse474-dfs port-forward svc/metadata 8002:8002
kubectl -n cse474-dfs port-forward svc/node-registry 8003:8003
kubectl -n cse474-dfs port-forward svc/replication 8004:8004
kubectl -n cse474-dfs port-forward storage-0 8005:8005
kubectl -n cse474-dfs port-forward svc/grafana 3000:3000

# 1. File upload (Spec §9.1)
$reg = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8001/auth/register `
  -ContentType "application/json" `
  -Body '{"name":"Demo","email":"demo@mail.com","password":"StrongPassword123"}'
$TOKEN = $reg.data.token
[byte[]]$buf = New-Object byte[] (3MB); (New-Object Random).NextBytes($buf)
[IO.File]::WriteAllBytes("demo-3mb.bin", $buf)
curl.exe -s -X POST http://127.0.0.1:8002/files -H "Authorization: Bearer $TOKEN" -F "file=@demo-3mb.bin"

# 2. Chunk distribution across the 3 storage nodes (Spec §9.2)
curl.exe -s http://127.0.0.1:8002/files/1 -H "Authorization: Bearer $TOKEN"

# 3. Node failure (Spec §9.3) — scale down so the StatefulSet doesn't restart in <5s
kubectl -n cse474-dfs scale statefulset storage --replicas=2

# 4. Auto re-replication (Spec §9.4) — wait ~20s (15s timeout + worker)
curl.exe -s http://127.0.0.1:8003/nodes -H "X-Service-Token: $env:INTERNAL_SERVICE_TOKEN"
curl.exe -s http://127.0.0.1:8004/replication/tasks -H "X-Service-Token: $env:INTERNAL_SERVICE_TOKEN"
curl.exe -s http://127.0.0.1:8002/files/1 -H "Authorization: Bearer $TOKEN"

# Restore 3rd storage node
kubectl -n cse474-dfs scale statefulset storage --replicas=3

# 5. Metrics spike in Grafana (Spec §9.5)
# Open http://localhost:3000 -> CSE474 -> "CSE474 Distributed File Storage Overview"
# Generate traffic while watching panels move:
1..50 | ForEach-Object { curl.exe -s http://127.0.0.1:8002/files -H "Authorization: Bearer $TOKEN" > $null }

# 6. Chaos injection on storage-0 (Spec §9.6)
curl.exe -s -X POST http://127.0.0.1:8005/chaos/latency -H "X-Service-Token: $env:INTERNAL_SERVICE_TOKEN" -H "Content-Type: application/json" -d '{"latency_ms":500}'
curl.exe -s -X POST http://127.0.0.1:8005/chaos/error-rate -H "X-Service-Token: $env:INTERNAL_SERVICE_TOKEN" -H "Content-Type: application/json" -d '{"error_rate":0.5}'
# Confirm probes stay healthy:
curl.exe -s http://127.0.0.1:8005/health
curl.exe -s http://127.0.0.1:8005/ready
# Clear chaos:
curl.exe -s -X DELETE http://127.0.0.1:8005/chaos -H "X-Service-Token: $env:INTERNAL_SERVICE_TOKEN"

# 7. CI pipeline run & rollback (Spec §9.7)
# View green run in GitHub Actions -> Actions tab -> CSE474 CI/CD Pipeline.
# Trigger rollback demo: Run workflow -> simulate_failure = "true".

# 8. Kubernetes scaling, auto restart & readiness blocking (Spec §8 & §9.8)
kubectl -n cse474-dfs scale deployment metadata --replicas=4
kubectl -n cse474-dfs get pods -l app=metadata
# Auto restart demo: delete one pod and watch Kubernetes recreate it
kubectl -n cse474-dfs delete pod -l app=auth --wait=false
kubectl -n cse474-dfs get pods -l app=auth -w
# Readiness failure blocks traffic: stop postgres briefly and verify auth/metadata /ready returns 503
# and kubectl get endpoints shows pods removed until postgres returns.
kubectl -n cse474-dfs scale statefulset postgres --replicas=0
kubectl -n cse474-dfs get endpoints auth metadata
kubectl -n cse474-dfs scale statefulset postgres --replicas=1
```

---

## Part B: Spec Requirement Audit Table

| Spec Section | Requirement | Status | Evidence / Notes |
| :--- | :--- | :--- | :--- |
| §1 | 5 independent microservices + 3 storage node instances | **done** | `services/{auth,metadata,node-registry,replication,storage-node}`, verified live with 3 storage nodes in `tests/e2e_test.py --local`. |
| §2 | REST-only communication | **done** | All inter-service calls use HTTP/REST (`httpx`). |
| §2 | Own DB (no shared DB) | **partial** | One PostgreSQL container hosts 4 separate DBs + 4 users with `REVOKE ALL FROM PUBLIC` (logical isolation for 8 GB RAM constraint); storage nodes each own a separate SQLite file + volume. |
| §2 | `GET /health` & `GET /ready` | **done** | Implemented in `templates/service_common.py`, synced to all 5 services; `/ready` checks DB connectivity. |
| §2 | Containerized (Dockerfile per service) | **done** | All 5 standalone `Dockerfile`s built cleanly with Docker `29.10.2` and ran under Compose `v5.8.1`. |
| §2 | K8s deployment files (`replicas=2`, storage StatefulSet `replicas=3` + PVC) | **done** | All `k8s/` manifests intact (`Deployment replicas=2`, `StatefulSet storage replicas=3` with PVC, Service, Headless Service, ConfigMaps incl. Grafana provisioning, Secret examples, `ghcr.io/ahmed-yehia511/...`). Live-deployed on GitHub Actions Minikube (see Part D). |
| §2 | Unit tests & API docs | **done** | Pytest suites for all 5 services + workflow tests pass (**29/29**); `docs/API.md` + FastAPI `/docs`. |
| §2.1 | Per-service ERD + Sequence Diagram | **done** | `docs/SERVICES.md` (Mermaid). |
| §2.1 | Event-Driven Architecture (2+ real systems), Collaboration, Deployment diagrams | **done** | `docs/ARCHITECTURE.md` (cites GFS/HDFS, Amazon S3, Ceph) and exported `.svg`/`.png` images in `docs/diagrams/exports/`. |
| §3 | Standard JSON success/error envelope | **done** | Verified across all endpoints including 404/422/503. |
| §4 | Prometheus `/metrics` + Grafana + JSON logs to stdout | **done** | Live-verified in both Docker Compose and Minikube (`k8s-demo` Proof 5): all 5 Prometheus scrape jobs `up`, Grafana `11.1.0` healthy with `Prometheus` datasource and `CSE474 Distributed File Storage Overview` auto-provisioned via ConfigMaps. |
| §5.1 | Auth Service (register, login, refresh, verify, hashed pw/refresh) | **done** | `services/auth`, bcrypt + SHA-256 refresh rotation + PyJWT + fail-fast secrets (`7 passed`). |
| §5.2 | Metadata Service (upload/list/get/download/delete + chunk replica endpoints) | **done** | `services/metadata`, 1 MB chunks, SHA-256, non-blocking upload (`asyncio.to_thread`), fallback download, owner isolation (`5 passed`). |
| §5.3 | Storage Node (PUT/GET/DELETE, register, 5 s heartbeat, chaos endpoints) | **done** | `services/storage-node`, SQLite, atomic writes, chaos isolated from probes (`3 passed`). |
| §5.4 | Node Registry (register, heartbeat, list by status, 15 s failure detector) | **done** | `services/node-registry`, retryable notifications, `SKIP LOCKED` (`4 passed`). |
| §5.5 | Replication (plan, node-down, tasks, integrity/check) | **done** | `services/replication`, balanced placement, stale `IN_PROGRESS` reclaim, persistent retry worker, `SKIP LOCKED` (`7 passed`). |
| §7 | CI/CD (8 stages + GHCR + Minikube + smoke test + tag + rollback) | **done** | Green run [`52036675650`](https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52036675650) (`b4899ea`, 14/14 jobs, tag **`v1.0.6`**) and real verified rollback drill [`52035316419`](https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52035316419) (`:eb9f775...` → `:0e98759...`). |
| §8 | K8s demos (auto restart, readiness blocking, scaling) | **done** | Live-proven on GitHub Actions Minikube in `k8s-demo` [`52037553999`](https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52037553999) (Proofs 1–5 all passed with strict assertions). |
| §9 | Final demonstration commands & live proof | **done** | Verified across local E2E, Docker Compose, `ci-cd.yml`, and `k8s-demo.yml` (except live Grafana screenshot of metric spikes under load/chaos). |

---

## Part C: Real Execution Results (2026-12-23)

### 1. Local 7-Process E2E (`python tests/e2e_test.py --local`) — PASSED
- All 5 services + 3 Storage Nodes started and became `READY`.
- Initial 3 MB chunk distribution: `{1: ['storage-0', 'storage-1'], 2: ['storage-1', 'storage-2'], 3: ['storage-0', 'storage-2']}`.
- Download #1 SHA-256 verified: `c37e17890c309dde...`.
- Killed `storage-0` → auto re-replicated to `{1: ['storage-1', 'storage-2'], 2: ['storage-1', 'storage-2'], 3: ['storage-1', 'storage-2']}`.
- Integrity check: `checked_chunks: 3, healthy_chunks: 3, under_replicated_chunks: 0, corrupt_replicas: 0, missing_replicas: 0`.
- Chaos injection (`error_rate=1.0`) returned `503` on `/objects/*` while `/health`, `/ready`, `/metrics` stayed `200`.

### 2. Docker Compose Live Demo (`docker compose up --build -d`) — PASSED
Environment: Docker Engine `29.10.2` (WSL2, `3.7 GiB` RAM available), Docker Compose `v5.8.1`.
All 5 service images built cleanly from their standalone Dockerfiles. All 10 containers started (`postgres`, `auth`, `node-registry`, `replication`, `metadata`, `storage-0`, `storage-1`, `storage-2`, `prometheus`, `grafana`).

- **PostgreSQL fix discovered during first run:** WSL2 virtual disk `fsync` during initial `initdb` exceeded 50 s, so `postgres` healthcheck in `docker-compose.yml` was updated to `start_period: 120s`, `retries: 20`.
- **PostgreSQL DB isolation verified:**
  ```text
  auth_user -> metadata_db exit code: 2
  psql: error: FATAL: permission denied for database "metadata_db"
  DETAIL: User does not have CONNECT privilege.
  ```
- **3 MB upload & initial distribution:**
  ```json
  {"file_id": 1, "filename": "compose-3mb.bin", "size": 3145728, "chunks": 3, "replication_factor": 2, "status": "AVAILABLE"}
  ```
  Distribution: `{1: ['storage-0', 'storage-1'], 2: ['storage-0', 'storage-1'], 3: ['storage-0', 'storage-2']}`
- **Download #1 SHA-256:** `3d143a5a6095a1dc90b3a0f8e42af48e5a3df423556b189e6b95672f21b312a1`
- **Container failure (`docker compose stop storage-0`) & auto re-replication:**
  - Healed in **16.2 s**!
  - New distribution: `{1: ['storage-1', 'storage-2'], 2: ['storage-1', 'storage-2'], 3: ['storage-1', 'storage-2']}`
  - Replication tasks: `(3, '3', 'storage-2', '->', 'storage-1', 'COMPLETED', 'attempts=1')`, `(2, '2', 'storage-1', '->', 'storage-2', 'COMPLETED', 'attempts=1')`, `(1, '1', 'storage-1', '->', 'storage-2', 'COMPLETED', 'attempts=1')`
- **Download #2 (after failure) SHA-256:** `3d143a5a6095a1dc90b3a0f8e42af48e5a3df423556b189e6b95672f21b312a1` (exact match).
- **Integrity check:** `{'checked_chunks': 3, 'healthy_chunks': 3, 'under_replicated_chunks': 0, 'corrupt_replicas': 0, 'missing_replicas': 0, 'repair_tasks_created': 0, 'issues': []}`
- **Chaos injection (`latency_ms=300`, `error_rate=1.0` on surviving node):**
  - `/health`: `200`, `/ready`: `200`, `/metrics`: `200`
  - `/objects/c-1`: HTTP `503` (`510 ms`), cleared cleanly afterwards.
- **Prometheus (`/api/v1/targets`):** `auth`, `metadata`, `node-registry`, `replication`, `storage-1`, `storage-2` all **`up`**; `storage-0` correctly **`down`**.
- **Grafana (`/api/health` & `/api/search`):** `11.1.0` healthy (`database: ok`), provisioned dashboard **`CSE474 Distributed File Storage Overview`** loaded automatically in folder `CSE474`.
- **Clean shutdown:** `docker compose down` completed with zero running containers before attempting Minikube.

### 3. Live Kubernetes Cluster Startup — BLOCKED (Windows 10 Environment)
Environment: Windows 10 Pro 22H2, `kubectl v1.36.1`, `minikube v1.39.0`, Docker Engine `29.10.2` (WSL2).
- **Minikube attempt:** `minikube start --driver=docker --memory=2800 --cpus=2` failed with:
  ```text
  X Exiting due to DRV_UNSUPPORTED_OS: The driver 'docker' is not supported on windows/amd64
  ```
- **kind attempt:** live cluster startup via `kind` was blocked on Windows 10 by `kubeadm init` failing with `exit status 1` (as reported from the local environment).
- `Microsoft-Hyper-V-All` is `Disabled`; `virtualbox`, `podman`, and `qemu2` are not installed; `kubectl config get-contexts` is empty.
- All Kubernetes manifests remain **intact** in `k8s/` (Deployments `replicas: 2`, Storage Node StatefulSet `replicas: 3` with PVC per pod, headless + ClusterIP Services, ConfigMaps, Secret examples, Prometheus/Grafana, PostgreSQL StatefulSet) and are deployed & smoke-tested automatically inside the Linux runner in `.github/workflows/ci-cd.yml`.
- Per project rules, no system setting changes were performed without approval. To run the live Kubernetes demos locally, use Docker Desktop's built-in Kubernetes, Linux `minikube` inside WSL2 `Ubuntu`, or Hyper-V (admin + reboot).

---

## Part D: GitHub Actions Live CI/CD & Minikube Proofs (2026-12-27)

Private repository: https://github.com/ahmed-yehia511/cse474-distributed-storage  
Release tags: **`v1.0.6`** (`b4899ea`), `v1.0.3` (`0e98759`), `v1.0.1` (`f9b7587`).

- **Final full green CI/CD run (`b4899ea`, no `[skip ci]`):**  
  https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52036675650 — **14/14 jobs passed**, tagged **`v1.0.6`**.
- **Real rollback drill (`simulate_failure=true`, `eb9f775` over `v1.0.3` / `0e98759`):**  
  https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52035316419 — `Automatic Rollback on Failure` reverted all 4 Deployments + `statefulset/storage` from `:eb9f7750e5c253351e6e6b4296060636838422ed` → `:0e987597a55f0e08cec39ebdb5798d765baafb23` and passed strict image-tag assertions (`8. Tag Release` skipped).
- **Final `k8s-demo` run (`b4899ea`, Proofs 1–5):**  
  https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52037553999 — **SUCCESS (5/5 proofs passed)**:
  1. Automatic container restart (`auth` pod killed via `SIGTERM`, `restartCount` `0 -> 1`, `Ready=true`)
  2. Readiness failure blocks traffic (`postgres=0` emptied `auth` Service endpoints; restoring repopulated them)
  3. Horizontal scaling (`deployment/metadata` `2 -> 4 -> 2` ready replicas)
  4. Storage failure & auto re-replication (`storage-2` scaled down & marked `DOWN`, all chunks healed to `storage-0/1`, Download #2 SHA-256 matched, integrity check `6/6` healthy)
  5. **Prometheus targets & Grafana ConfigMap provisioning:** all 5 scrape jobs `up` (`auth`, `metadata`, `node-registry`, `replication`, `storage-0/1/2`), Grafana `11.1.0` healthy (`database: ok`), datasource `['Prometheus']`, dashboards `['CSE474', 'CSE474 Distributed File Storage Overview']` auto-loaded.

*(Still not captured: live visual Grafana screenshot showing graphs moving under load/chaos, chaos injection inside K8s, and concurrent Postgres `SKIP LOCKED` stress test.)*
