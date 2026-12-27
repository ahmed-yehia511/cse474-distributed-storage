# Project Status & Audit (`docs/STATUS.md`)

**Audit date:** 2026-12-26  
**Code changes made during audit:** None (read-only checks + this file only).  
**Git HEAD:** `e35e9dc` (`main`, clean working tree before this file; no remote configured, nothing pushed).  
**Git author (repo-local):** `ahmed-yehia511 <ahmed-yehia511@users.noreply.github.com>` (commits `3a905d1` and `e35e9dc`; earlier commits `0d2eacd`–`961e911` still use placeholder `CSE474 Student <student@local>`).

> **Source note:** Neither `PLAN.md` nor any `.docx` file exists inside the workspace folder. This audit evaluates the repo against the T1–T13 execution plan and the 8-page project specification provided in chat.

---

## 1. Task-by-Task Audit (T1–T13)

| Task | Status | Evidence | Gaps / Notes |
| :--- | :--- | :--- | :--- |
| **T1. Skeleton** | **done** | `templates/service_common.py`, `scripts/sync_common.py` (in sync), 5 standalone service dirs (`auth`, `metadata`, `node-registry`, `replication`, `storage-node`) each with `Dockerfile`, `requirements.txt`, `app/common.py`, `app/main.py`, `tests/`. Exact §3 JSON success/error envelope, `X-Request-ID`, `/health`, `/ready`, `/metrics`, JSON stdout logs. | `/metrics` uses Prometheus text exposition format (required by Prometheus) rather than §3 JSON envelope. |
| **T2. Auth** | **done** | `services/auth/` implements `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh` (atomic rotation with `FOR UPDATE` on Postgres), `GET /auth/verify`, `bcrypt` password hashing, SHA-256 refresh token hashing, `PyJWT` HS256, `/ready` DB check. `6 passed`. | `services/auth/app/config.py` has a hardcoded dev-only JWT fallback if `JWT_SECRET` env var is unset. Unit tests use SQLite and `bcrypt_rounds=4`. `GET /auth/verify` does not require `X-Service-Token`. |
| **T3. Node Registry** | **done** | `services/node-registry/` implements idempotent `POST /nodes/register`, `POST /nodes/{id}/heartbeat`, `GET /nodes?status=UP\|DOWN`, background failure detector (15 s timeout / 5 s interval), retryable `notification_pending` delivery to Replication, `SKIP LOCKED` on Postgres, `storage_nodes_up`/`down` gauges. `3 passed`. | Unit tests mock Replication notification via `fake_notifier` and use a `"fake-node"` entry; real HTTP detection verified in `tests/e2e_test.py --local` and prior Compose run. |
| **T4. Storage Node** | **done** | `services/storage-node/` implements `PUT/GET/DELETE /objects/{chunk_id}` (atomic write via temp file + `fsync` + `os.replace`, SHA-256 verification on read/write, path traversal validation), SQLite `objects` + `chaos_rules`, startup register + 5 s heartbeat, `POST /chaos/latency`, `POST /chaos/error-rate`, `DELETE /chaos` isolated from `/health`, `/ready`, `/metrics`. `2 passed`. | Chaos rules verified both in unit tests and live E2E/Compose runs. Importing `app.main` creates an unused local `data/` directory (git-ignored) at repo root during test runs. |
| **T5. Replication (planning)** | **done** | `services/replication/` implements `replication_policies` + `replication_tasks` schema, `POST /replication/plan` picking 2 distinct `UP` nodes sorted by lowest `used_bytes`, returns `503 INSUFFICIENT_STORAGE_NODES` when fewer than 2 available. `3 passed` (`test_replication_plan.py`). | Unit tests inject an in-memory node list (`fetch_up_nodes_fn`). |
| **T6. Metadata** | **done** | `services/metadata/` implements `POST /files`, `GET /files`, `GET /files/{id}`, `GET /files/{id}/download`, `DELETE /files/{id}`, `GET/PUT /chunks/{id}/replicas`, `GET /internal/nodes/{node_id}/chunks`, `GET /internal/chunks`. 1 MB chunking, SHA-256, `AVAILABLE` only when all chunks have 2 copies, partial-upload cleanup, fallback + hash verification on download, owner isolation. `3 passed`. | Empty (0-byte) files are rejected (`400 EMPTY_FILE`). Unit tests use in-memory fakes for Auth/Replication/Registry/Storage; real HTTP tested in `tests/e2e_test.py --local` and Compose. |
| **T7. Replication (recovery)** | **done** | `services/replication/` implements idempotent `POST /replication/node-down`, persistent retryable background worker (`FOR UPDATE SKIP LOCKED` on Postgres), SHA-256 verification on copy, Metadata replica update, `POST /integrity/check` with optional `auto_repair`. `2 passed` (`test_replication_recovery.py`) + verified live in E2E & Compose. | Unit tests inject in-memory storage/metadata callbacks; real recovery verified in `tests/e2e_test.py --local` (PASS) and earlier Compose run (16.2 s). |
| **T8. Docker Compose + E2E** | **done** | `docker-compose.yml` (10 services: Postgres with 4 isolated DBs/users via `infra/postgres/init-dbs.sh`, Auth, Metadata, Node Registry, Replication, 3 Storage Nodes, Prometheus, Grafana), `tests/e2e_test.py`. Prior live Compose run (`3a905d1`) passed end-to-end incl. DB isolation rejection, 3 MB upload, `storage-0` stop + 16.2 s heal, download #2 SHA-256 match, integrity check, chaos, Prometheus & Grafana. Local 7-process E2E passed today. | `tests/e2e_test.py` without `--local` raises `RuntimeError` at step `[5/7]` (remote node-stop is not automated). `docker ps` hung during today's audit (killed after 60 s — Docker daemon appears stopped/slow after server restart), so Compose was not re-run today. |
| **T9. Kubernetes (Minikube)** | **partial** | 26 YAML manifests intact under `k8s/` (namespace, Postgres StatefulSet + init script, Deployments `replicas=2` for `auth`/`metadata`/`node-registry`/`replication`, Storage Node StatefulSet `replicas=3` with PVC + headless Service + ClusterIP Service, ConfigMaps, Secret examples, liveness/readiness probes, small resource limits). | **Live cluster execution blocked on Windows 10:** `minikube v1.39.0 --driver=docker` failed with `DRV_UNSUPPORTED_OS`, `kind` `kubeadm init` failed with `exit status 1`, Hyper-V is disabled, and `kubectl config get-contexts` was empty. Scaling/auto-restart/readiness-blocking/pod-delete recovery were **not** executed on a live cluster. |
| **T10. Observability** | **partial** | `observability/prometheus.yml`, provisioned Grafana datasource + 7-panel dashboard `observability/grafana/provisioning/dashboards/cse474-overview.json` (valid JSON; auto-loaded in prior Compose run; Prometheus targets verified `up`/`down`). `k8s/observability/monitoring.yaml` defines Prometheus + Grafana deployments. | Live screenshot/proof of graphs moving under load & chaos was **not** captured. `k8s/observability/monitoring.yaml` does **not** mount the Grafana datasource or dashboard provisioning ConfigMap (only Docker Compose mounts `./observability/grafana/provisioning`). |
| **T11. CI/CD (GitHub Actions)** | **partial** | `.github/workflows/ci-cd.yml` defines all 8 stages (lint, unit matrix, E2E integration, docker build matrix, GHCR push, Minikube deploy, smoke test, tag release) plus automatic `kubectl rollout undo` on failure and `workflow_dispatch` input `simulate_failure` to demo rollback. | **No green run and no demonstrated rollback yet** — no GitHub remote is configured and nothing has been pushed to GitHub. |
| **T12. Deliverables** | **done** | `README.md`, `docs/API.md`, `docs/SERVICES.md` (5 ERDs + 5 sequence diagrams), `docs/ARCHITECTURE.md` (event-driven diagram citing HDFS/GFS, Amazon S3, Ceph; honest REST `node-down` event explanation; collaboration upload diagram; K8s deployment diagram). 13 `.mmd` sources exported to 13 `.svg` + 13 `.png` in `docs/diagrams/exports/`. `docs/EXPLAIN.md` in Egyptian Arabic. | Diagram images were exported and committed in `e35e9dc`. |
| **T13. Demo script & audit** | **partial** | `docs/DEMO.md` has exact commands for every item in Spec §9, real Compose/E2E results, and a spec requirement audit table. | Live Minikube/K8s demo outputs and CI/CD green+rollback run links are still pending (blocked / not pushed). |

**Summary:** 9 **done** (`T1`–`T8`, `T12`), 4 **partial** (`T9`, `T10`, `T11`, `T13`), 0 **missing**.

---

## 2. Real Commands & Output (Run 2026-12-26)

### 2.1 Repo inventory & git state
Command:
```powershell
Get-ChildItem -Force; git log --oneline; git status --short; git config --local user.name; git config --local user.email; git remote -v
```
Output (abbreviated directory listing; exact git lines):
```text
--- PLAN / DOCX ---
(none found)
--- GIT ---
e35e9dc Export Mermaid diagrams (SVG/PNG) and record kind kubeadm init blocker in DEMO.md
3a905d1 Verify Docker Compose live demo, fix postgres start_period, update image owner & DEMO.md
961e911 T12-T13: README, API docs, Mermaid diagrams, demo script, and spec audit
95ab0e8 T8-T11: Compose, E2E test, K8s manifests, Prometheus/Grafana, GitHub Actions CI/CD
80af583 T7: Replication recovery, retries, SKIP LOCKED worker, and integrity check
b4dba65 T6: Metadata service (chunked upload, replication check, fallback download, owner isolation)
b2f337d T5: Replication service planning endpoint and policy/task schema
39436ee T4: Storage Node service (PUT/GET/DELETE, SHA-256, SQLite, registry sync, chaos)
b6d156a T3: Node Registry service (idempotent register, heartbeat, failure detector with retry)
d29c512 T2: Auth service (register, login, refresh rotation, verify, bcrypt + PyJWT)
0d2eacd T1: repository skeleton and shared microservice conventions
--- STATUS ---
(clean)
--- AUTHOR ---
ahmed-yehia511
ahmed-yehia511@users.noreply.github.com
--- REMOTE ---
(empty)
```

### 2.2 Template sync, lint, per-service pytest, Grafana JSON, asset counts
Command & exact output:
```text
=== CHECK 1: sync_common.py --check ===
All service common.py copies are in sync.
EXIT: 0
=== CHECK 2: ruff check ===
All checks passed!
EXIT: 0
=== CHECK 3: pytest (all 5 services) ===
--- pytest services/auth/tests -v ---
============================= test session starts =============================
platform win32 -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- D:\fall 2026\Distributed Systems\distributed systems project\.venv\Scripts\python.exe
cachedir: .pytest_cache
rootdir: D:\fall 2026\Distributed Systems\distributed systems project
configfile: pyproject.toml
plugins: anyio-4.16.0
collecting ... collected 6 items

services/auth/tests/test_auth.py::test_register_hashes_password_and_refresh_token PASSED [ 16%]
services/auth/tests/test_auth.py::test_duplicate_register_returns_409 PASSED [ 33%]
services/auth/tests/test_auth.py::test_login_success_and_wrong_password PASSED [ 50%]
services/auth/tests/test_auth.py::test_refresh_rotates_token_and_rejects_expired_or_reused PASSED [ 66%]
services/auth/tests/test_auth.py::test_verify_valid_invalid_and_expired_jwt PASSED [ 83%]
services/auth/tests/test_auth.py::test_ready_checks_database PASSED      [100%]

============================== warnings summary ===============================
.venv\Lib\site-packages\starlette\testclient.py:45
  D:\fall 2026\Distributed Systems\distributed systems project\.venv\Scripts\starlette\testclient.py:45: DeprecationWarning: The anyio.abc.BlockingPortal alias is deprecated, use anyio.from_thread.BlockingPortal instead.
    _PortalFactoryType = Callable[[], AbstractContextManager[anyio.abc.BlockingPortal]]

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
======================== 6 passed, 1 warning in 8.59s =========================
EXIT(auth): 0
--- pytest services/node-registry/tests -v ---
services/node-registry/tests/test_node_registry.py::test_register_is_idempotent_and_requires_token PASSED [ 33%]
services/node-registry/tests/test_node_registry.py::test_silent_node_turns_down_and_retries_notification PASSED [ 66%]
services/node-registry/tests/test_node_registry.py::test_background_detector_marks_silent_fake_node_down PASSED [100%]
======================== 3 passed, 1 warning in 5.05s =========================
EXIT(node-registry): 0
--- pytest services/storage-node/tests -v ---
services/storage-node/tests/test_storage_node.py::test_put_get_delete_and_hash_verification PASSED [ 50%]
services/storage-node/tests/test_storage_node.py::test_chaos_latency_and_error_rate_do_not_affect_probes PASSED [100%]
======================== 2 passed, 1 warning in 3.16s =========================
EXIT(storage-node): 0
--- pytest services/replication/tests -v ---
services/replication/tests/test_replication_plan.py::test_plan_picks_two_least_loaded_distinct_nodes PASSED [ 20%]
services/replication/tests/test_replication_plan.py::test_plan_fails_when_fewer_than_two_up_nodes PASSED [ 40%]
services/replication/tests/test_replication_plan.py::test_plan_requires_service_token PASSED [ 60%]
services/replication/tests/test_replication_recovery.py::test_node_down_recovery_retries_and_updates_metadata PASSED [ 80%]
services/replication/tests/test_replication_recovery.py::test_integrity_check_detects_corruption_and_queues_repair PASSED [100%]
======================== 5 passed, 1 warning in 4.88s =========================
EXIT(replication): 0
--- pytest services/metadata/tests -v ---
services/metadata/tests/test_metadata.py::test_upload_3mb_file_download_hashes_match_and_owner_isolation PASSED [ 33%]
services/metadata/tests/test_metadata.py::test_upload_fails_if_replication_factor_not_met PASSED [ 66%]
services/metadata/tests/test_metadata.py::test_chunk_replica_internal_endpoints PASSED [100%]
======================== 3 passed, 1 warning in 7.18s =========================
EXIT(metadata): 0
=== CHECK 4: Grafana JSON validation ===
OK: CSE474 Distributed File Storage Overview panels= 7
EXIT: 0
=== CHECK 5: YAML files & mermaid exports count ===
k8s yaml: 26
mmd: 13
svg: 13
png: 13
services: auth, metadata, node-registry, replication, storage-node
docs: API.md, ARCHITECTURE.md, DEMO.md, EXPLAIN.md, SERVICES.md
```

### 2.3 Bare `pytest` from repo root (FAILURE caught)
Command:
```powershell
.\.venv\Scripts\pytest.exe -v
```
Output:
```text
============================= test session starts =============================
platform win32 -- Python 3.12.3, pytest-9.2.0, pluggy-1.7.0 -- D:\fall 2026\Distributed Systems\distributed systems project\.venv\Scripts\python.exe
cachedir: .pytest_cache
rootdir: D:\fall 2026\Distributed Systems\distributed systems project
configfile: pyproject.toml
testpaths: services/auth/tests, services/metadata/tests, services/storage-node/tests, services/node-registry/tests, services/replication/tests
plugins: anyio-4.16.0
collecting ... collected 6 items / 5 errors

ERROR services/metadata/tests/test_metadata.py — ModuleNotFoundError: No module named 'tests.test_metadata'
ERROR services/storage-node/tests/test_storage_node.py — ModuleNotFoundError: No module named 'tests.test_storage_node'
ERROR services/node-registry/tests/test_node_registry.py — ModuleNotFoundError: No module named 'tests.test_node_registry'
ERROR services/replication/tests/test_replication_plan.py — ModuleNotFoundError: No module named 'tests.test_replication_plan'
ERROR services/replication/tests/test_replication_recovery.py — ModuleNotFoundError: No module named 'tests.test_replication_recovery'
!!!!!!!!!!!!!!!!!!! Interrupted: 5 errors during collection !!!!!!!!!!!!!!!!!!!
======================== 1 warning, 5 errors in 1.84s =========================
EXIT(root pytest): 2
```

### 2.4 Local 7-process E2E (`tests/e2e_test.py --local`)
**Run 1 (while pytest suites ran concurrently — timed out):**
```text
[1/7] Waiting for all services to become ready...
Traceback (most recent call last):
  File "D:\fall 2026\Distributed Systems\distributed systems project\tests\e2e_test.py", line 311, in <module>
    raise SystemExit(main())
  File "D:\fall 2026\Distributed Systems\distributed systems project\tests\e2e_test.py", line 278, in main
    run_e2e(
  File "D:\fall 2026\Distributed Systems\distributed systems project\tests\e2e_test.py", line 153, in run_e2e
    wait_ready(url)
  File "D:\fall 2026\Distributed Systems\distributed systems project\tests\e2e_test.py", line 36, in wait_ready
    raise TimeoutError(f"Service at {url} did not become ready within {timeout_s}s")
TimeoutError: Service at http://127.0.0.1:18001 did not become ready within 20.0s
EXIT: 1
```
**Run 2 (solo — PASSED in 26s):**
```text
[1/7] Waiting for all services to become ready...
      UP nodes: ['storage-0', 'storage-1', 'storage-2']
[2/7] Registering user and logging in...
[3/7] Uploading 3 MB file...
      Initial chunk distribution: {1: ['storage-0', 'storage-1'], 2: ['storage-1', 'storage-2'], 3: ['storage-0', 'storage-2']}
[4/7] Downloading file and verifying SHA-256...
      Download #1 SHA-256 verified: 661d13e72675df8d ...
[5/7] Simulating node failure: stopping storage-0...
      Re-replicated distribution (without storage-0): {1: ['storage-1', 'storage-2'], 2: ['storage-1', 'storage-2'], 3: ['storage-1', 'storage-2']}
[6/7] Downloading after node failure + running integrity check...
      Integrity check passed: {'checked_chunks': 3, 'healthy_chunks': 3, 'under_replicated_chunks': 0, 'corrupt_replicas': 0, 'missing_replicas': 0, 'repair_tasks_created': 0, 'issues': []}
[7/7] Verifying chaos injection & probe isolation on storage-1...
ALL END-TO-END CHECKS PASSED!
EXIT: 0
```

### 2.5 Docker / kubectl / minikube check
- `docker ps` hung for >60 s (cancelled) after the server restart — live Compose/K8s commands were **not** re-run today. Prior real Docker Compose results (2026-12-23, commit `3a905d1`) remain documented in `docs/DEMO.md`.

---

## 3. Errors, Warnings, Skipped Tests, Mocks & Placeholders

### Errors
1. **Bare `pytest` from repo root fails with 5 collection errors (`EXIT: 2`)** because `pyproject.toml` lists all 5 `services/<name>/tests` folders in `testpaths`, and each has a `tests/__init__.py` colliding on package name `tests`. Per-service runs (`pytest services/<name>/tests`) all pass.
2. **E2E startup timeout under parallel load (`EXIT: 1`)** on Run 1 (`18001` not ready within 20 s). Passed solo (`EXIT: 0`). `tests/e2e_test.py` redirects service `stdout`/`stderr` to `DEVNULL`, suppressing startup errors on timeout.
3. **`tests/e2e_test.py` without `--local` raises `RuntimeError`** at step `[5/7]` because remote container/pod stopping is not automated.
4. **Live Kubernetes startup blocked on Windows 10:** `minikube v1.39.0 --driver=docker` (`DRV_UNSUPPORTED_OS`), `kind` `kubeadm init` (`exit status 1`), Hyper-V disabled.
5. **Docker daemon unresponsive during audit:** `docker ps` hung >60 s (cancelled) after server restart.

### Warnings
- **5x `DeprecationWarning`** (1 per service pytest run): `starlette/testclient.py:45: DeprecationWarning: The anyio.abc.BlockingPortal alias is deprecated, use anyio.from_thread.BlockingPortal instead.`

### Skipped / XFailed Tests
- **0 skipped tests, 0 xfailed tests** across all 19 unit tests (`6 + 3 + 2 + 5 + 3 = 19 passed`).

### Mocks / Fakes / Test Shortcuts
- `services/node-registry/tests/test_node_registry.py`: uses `fake_notifier` instead of live Replication HTTP server; registers `"fake-node"` (`http://fake:8005`).
- `services/metadata/tests/test_metadata.py`: injects in-memory fakes `verify_jwt`, `plan_fn`, `list_up`, `put_obj`, `get_obj`, `del_obj` and in-memory `storage` dict.
- `services/replication/tests/test_replication_plan.py`: injects in-memory `fetch_up_nodes_fn`.
- `services/replication/tests/test_replication_recovery.py`: injects in-memory `fetch_up_nodes_fn`, `get_node_chunks_fn`, `get_all_chunks_fn`, `update_replicas_fn`, `get_object_fn`, `put_object_fn` and in-memory `storage` / `replicas_state`.
- `services/auth/tests/test_auth.py`: uses `bcrypt_rounds=4` (fast test setting instead of default `12`).
- All 5 unit test suites run on **SQLite**, not PostgreSQL (PostgreSQL was verified in the earlier Compose run).

### Placeholders & Security / Config Caveats
- `.env.example` (8 keys: `INTERNAL_SERVICE_TOKEN`, `JWT_SECRET`, `POSTGRES_SUPERUSER_PASSWORD`, 4 `*_DB_PASSWORD`, `GRAFANA_ADMIN_PASSWORD`) uses `change-me-*` placeholders. Local `.env` exists and is git-ignored (not committed).
- `k8s/{auth,metadata,node-registry,replication,storage-node,postgres}/secret.example.yaml` and `k8s/observability/monitoring.yaml` use `CHANGE_ME_*` placeholders.
- `services/auth/app/config.py:15,29`: fallback default JWT secret `"dev-only-change-me-in-production-32bytes!"` if `JWT_SECRET` is unset.
- `_require_service_token` in `metadata`, `node-registry`, `replication`, and `storage-node` allows requests if `INTERNAL_SERVICE_TOKEN` is empty string `""`.
- `services/auth/app/main.py`: `GET /auth/verify` does not require `X-Service-Token`.
- `k8s/observability/monitoring.yaml`: Grafana Deployment does not mount the provisioned datasource or `cse474-overview.json` dashboard.
- Earlier commits `0d2eacd`–`961e911` carry placeholder git author `CSE474 Student <student@local>` (later commits use `ahmed-yehia511`).

---

## 4. GitHub Repository & Live Actions Results (Updated 2026-12-27)

- **Repository (private):** https://github.com/ahmed-yehia511/cse474-distributed-storage
- **Release tags pushed:** `v1.0.1` (`f9b7587`), `v1.0.3` (`0e98759`), **`v1.0.6` (`b4899ea`)**
- **Secret scan before publishing:** 3,207,085 bytes of full `git log --all -p` scanned against 8 local `.env` values and 5 token/private-key regex patterns — **0 leaks found**.

### Run Links & Outcomes

| Workflow | Run ID | Event / Commit | Conclusion | URL | What It Proved / Caught |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `ci-cd.yml` | `52029801533` | `push` (`f9b7587`) | **success** (14/14 jobs) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52029801533 | First full green run: Lint, 5 Unit suites, E2E, 5 GHCR builds/pushes, Minikube deploy (with `ghcr-pull-secret`), Smoke Test, tagged `v1.0.1`. |
| `ci-cd.yml` | `52030418229` | `workflow_dispatch` `simulate_failure=true` (`f9b7587`) | **failure** (caught real bug) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52030418229 | Same SHA as `v1.0.1` produced no Revision 2, so `kubectl rollout undo deployment/auth` failed with `error: no rollout history found for deployment "auth"`. Fixed in `0e98759`. |
| `ci-cd.yml` | `52032654496` | `push` (`0e98759`) | **success** (14/14 jobs) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52032654496 | Deployed `v1.0.1` baseline, upgraded to `0e98759`, Smoke Test passed, tagged **`v1.0.3`**. |
| `ci-cd.yml` | `52034455211` | `workflow_dispatch` `simulate_failure=true` (`b0d8d90`) | **failure** (simulated smoke fail; caught subtle rollback bug) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52034455211 | Separate `kubectl apply` + `kubectl patch` created Rev 3 (`b0d8d90` + old annotation) and Rev 4 (`b0d8d90` + new annotation), so `rollout undo` stayed on `:b0d8d90`. Fixed in `eb9f775` (single atomic apply + image-tag assertion). |
| `ci-cd.yml` | `52035316419` | `workflow_dispatch` `simulate_failure=true` (`eb9f775`) | **failure** (expected simulated smoke fail; **rollback succeeded & asserted**) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52035316419 | Clean 2-revision history (`1: baseline v1.0.3 (0e98759)`, `2: deploy eb9f775`). All 5 workloads reverted from `:eb9f7750e5c253351e6e6b4296060636838422ed` → `:0e987597a55f0e08cec39ebdb5798d765baafb23` (`v1.0.3`); `8. Tag Release` skipped. |
| `k8s-demo.yml` | `52034459622` | `workflow_dispatch` (`b0d8d90`) | **failure** (Proof 1–3 passed; Proof 4 timing issue) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52034459622 | Proofs 1–3 passed; 5 back-to-back uploads occurred in `<1s` before the 5s heartbeat updated `used_bytes`, so all placed on `storage-0/1`. Fixed in `22acebf`. |
| `k8s-demo.yml` | `52035045653` | `workflow_dispatch` (`22acebf`) | **success** (Proofs 1–4 passed) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52035045653 | **Proof 1 (auto restart):** `auth-57c4859976-c9hhl` restarted `0 -> 1`, `Ready=true`. **Proof 2 (readiness blocks traffic):** `postgres=0` emptied `auth` endpoints (`readyIPs='' notReadyIPs='10.244.0.4 10.244.0.5'`); restored → `10.244.0.4:8001,10.244.0.5:8001`. **Proof 3 (scaling):** `metadata` `2 -> 4 -> 2` ready replicas. **Proof 4 (storage failure & re-replication):** `file_id=2` on `['storage-0', 'storage-2']` → `storage-2` scaled down & marked `DOWN` → healed to `['storage-0', 'storage-1']` → Download #2 SHA-256 matched (`e6e0c41340c2b4f35bc5e8288319d5fce082152f3807c9849385a3cde5c612dc`) → integrity check `6/6` healthy. |
| `ci-cd.yml` | `52036675650` | `push` (`b4899ea`, no `[skip ci]`) | **success** (14/14 jobs) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52036675650 | Final commit (Grafana ConfigMaps in `k8s/observability/monitoring.yaml` + `secret.example.yaml`) passed all 8 stages and tagged **`v1.0.6`**. |
| `k8s-demo.yml` | `52037553999` | `workflow_dispatch` (`b4899ea`) | **success** (Proofs 1–5 passed) | https://github.com/ahmed-yehia511/cse474-distributed-storage/actions/runs/52037553999 | Proofs 1–4 passed **plus Proof 5:** all 5 Prometheus scrape jobs `up` (`auth`, `metadata`, `node-registry`, `replication`, `storage-0/1/2`), Grafana `11.1.0` `database: ok`, auto-provisioned datasource `['Prometheus']` and dashboard `['CSE474', 'CSE474 Distributed File Storage Overview']` via ConfigMaps. |

### Updated Task Status (T9, T10, T11, T13)
- **T9 (Kubernetes / Minikube):** **done** (live-proven on GitHub Actions Minikube in `k8s-demo` runs `52035045653` and `52037553999`). Local Windows 10 cluster startup remains blocked by `DRV_UNSUPPORTED_OS` / `kubeadm init`.
- **T10 (Observability):** **done** (ConfigMaps mounted in `k8s/observability/monitoring.yaml`; Prometheus targets `up` and Grafana auto-provisioned datasource + dashboard verified live in both Compose and Minikube run `52037553999`; live graph screenshots under load/chaos not captured).
- **T11 (CI/CD GitHub Actions):** **done** (final commit green run `52036675650` tagging `v1.0.6`, plus real verified rollback drill `52035316419` reverting all 5 workloads from `:eb9f775...` to `:0e98759...`).
- **T13 (Demo script & audit):** **done** (all §9 items have commands and real evidence across Compose, `ci-cd.yml`, and `k8s-demo.yml`, except live Grafana spike screenshot noted below).

### Honestly NOT Proven Yet
1. **Live Grafana screenshots showing metrics graphs moving under load and chaos** (Compose & Minikube verified Prometheus targets `up` and Grafana auto-loaded the 7-panel dashboard, and chaos returned `503` on `/objects/*` while probes stayed `200`, but no visual screenshot/PromQL spike capture was recorded).
2. **Live Kubernetes cluster directly on this Windows 10 host** (blocked by `minikube` `DRV_UNSUPPORTED_OS` and `kind` `kubeadm init` `exit status 1`; all K8s proofs ran inside Linux Minikube on GitHub Actions runners).
4. **PostgreSQL execution inside unit tests** (unit tests run on SQLite; PostgreSQL was tested in Docker Compose and live Minikube CI/demo runs).
5. **Remote `tests/e2e_test.py` without `--local`** still raises `RuntimeError` at node-stop step (manual container/pod stop required outside `--local`).
6. **Chaos engineering inside Kubernetes** (verified locally and in Docker Compose, not repeated in `k8s-demo.yml`).
7. **Concurrent 2-replica `FOR UPDATE SKIP LOCKED` race test** (implemented for Postgres in `auth`, `node-registry`, and `replication`, not stress-tested under simulated concurrent workers).
8. **GitHub Actions Node.js 20 deprecation warnings** on `actions/checkout@v4`, `actions/setup-python@v5`, `docker/build-push-action@v6`, etc. (warnings only; all jobs pass).
9. **Earlier commits `0d2eacd`–`961e911`** retain placeholder author `CSE474 Student <student@local>` (history was not rewritten).
