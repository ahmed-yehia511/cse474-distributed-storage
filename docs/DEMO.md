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
| §2 | Containerized (Dockerfile per service) | **done** | `services/<name>/Dockerfile` (`python:3.12-slim`, non-root). Image build **not run locally** (Docker not installed). |
| §2 | K8s deployment files (`replicas=2`, storage StatefulSet `replicas=3` + PVC) | **done** | `k8s/` manifests created. Live Minikube apply **not run locally** (Minikube/kubectl not installed). |
| §2 | Unit tests & API docs | **done** | Pytest suites for all 5 services pass; `docs/API.md` + FastAPI `/docs`. |
| §2.1 | Per-service ERD + Sequence Diagram | **done** | `docs/SERVICES.md` (Mermaid). |
| §2.1 | Event-Driven Architecture (2+ real systems), Collaboration, Deployment diagrams | **done** | `docs/ARCHITECTURE.md` (cites GFS/HDFS, Amazon S3, Ceph). Exported PNG/SVG images **missing** (Mermaid CLI not installed locally). |
| §3 | Standard JSON success/error envelope | **done** | Verified across all endpoints including 404/422/503. |
| §4 | Prometheus `/metrics` + Grafana + JSON logs to stdout | **done** | `/metrics` live on all services; JSON stdout logs verified; `observability/` dashboard provisioned (Grafana runtime not tested locally without Docker). |
| §5.1 | Auth Service (register, login, refresh, verify, hashed pw/refresh) | **done** | `services/auth`, bcrypt + SHA-256 refresh rotation + PyJWT (`6 passed`). |
| §5.2 | Metadata Service (upload/list/get/download/delete + chunk replica endpoints) | **done** | `services/metadata`, 1 MB chunks, SHA-256, fallback download, owner isolation (`3 passed`). |
| §5.3 | Storage Node (PUT/GET/DELETE, register, 5 s heartbeat, chaos endpoints) | **done** | `services/storage-node`, SQLite, atomic writes, chaos isolated from probes (`2 passed`). |
| §5.4 | Node Registry (register, heartbeat, list by status, 15 s failure detector) | **done** | `services/node-registry`, retryable notifications, `SKIP LOCKED` (`3 passed`). |
| §5.5 | Replication (plan, node-down, tasks, integrity/check) | **done** | `services/replication`, balanced placement, persistent retry worker, `SKIP LOCKED` (`5 passed`). |
| §7 | CI/CD (8 stages + GHCR + Minikube + smoke test + tag + rollback) | **partial** | `.github/workflows/ci-cd.yml` complete with `simulate_failure` rollback demo; no green run yet because repo has not been pushed to GitHub. |
| §8 | K8s demos (auto restart, readiness blocking, scaling) | **partial** | Manifests & exact commands in `docs/DEMO.md`; awaiting local Minikube or GitHub runner execution. |
| §9 | Final demonstration commands & live proof | **partial** | Local 7-process E2E verified end-to-end (`tests/e2e_test.py --local`); Grafana & Minikube live steps await Docker/Minikube installation. |
