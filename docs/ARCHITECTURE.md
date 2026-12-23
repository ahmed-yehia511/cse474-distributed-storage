# System Architecture Diagrams

All communication between services is **REST over HTTP** as required by Spec §2.  
Where the spec asks for an "Event-Driven" view, we represent failure/recovery notifications **honestly**: `Node Registry` detects a missed heartbeat (15 s timeout), persists `notification_pending = true`, and emits an at-least-once HTTP **node-down event notification** (`POST /replication/node-down`) to `Replication`, which persists durable `replication_tasks` processed asynchronously by a background worker.

> **Image export note:** GitHub renders Mermaid diagrams natively. To export PNG/SVG files locally (requires Node.js + `@mermaid-js/mermaid-cli`):
> `mmdc -i docs/ARCHITECTURE.md -o docs/exports/architecture.svg`

---

## 1. Event-Driven Architecture Diagram

**Real-world system references:**
1. **HDFS / Google File System (GFS):** Separates a centralized Metadata/NameNode coordinator from chunk/data nodes, splits files into fixed-size blocks/chunks, uses periodic heartbeats for failure detection, and re-replicates under-replicated blocks from surviving replicas.
2. **Amazon S3:** Stores immutable content-addressed/checksummed objects replicated durably across independent failure domains, runs background integrity verification (scrubbing/checksum audits), and exposes clean HTTP object APIs (`PUT`/`GET`/`DELETE`).
3. **Ceph (RADOS):** Uses distributed object placement rules, automated peer recovery/self-healing when an OSD goes down, and continuous scrubbing to detect silent corruption.

```mermaid
flowchart LR
    Client["Client (User / CLI)"]

    subgraph ControlPlane["Control & Metadata Plane"]
        Auth["Auth Service\n(JWT + bcrypt)"]
        Meta["Metadata Service\n(Chunker & Coordinator)"]
        Reg["Node Registry\n(Heartbeat & Failure Detector)"]
        Rep["Replication Service\n(Planner, Worker, Integrity)"]
    end

    subgraph DataPlane["Storage Data Plane (StatefulSet)"]
        S0["storage-0\n(SQLite + PVC)"]
        S1["storage-1\n(SQLite + PVC)"]
        S2["storage-2\n(SQLite + PVC)"]
    end

    subgraph Obs["Observability"]
        Prom["Prometheus"]
        Graf["Grafana"]
    end

    Client -- "REST: register/login" --> Auth
    Client -- "REST: POST /files, GET /files/:id/download" --> Meta
    Meta -- "REST: GET /auth/verify" --> Auth
    Meta -- "REST: POST /replication/plan" --> Rep
    Meta -- "REST: GET /nodes?status=UP" --> Reg
    Meta -- "REST: PUT/GET/DELETE /objects/:key" --> S0
    Meta -- "REST: PUT/GET/DELETE /objects/:key" --> S1
    Meta -- "REST: PUT/GET/DELETE /objects/:key" --> S2

    S0 -. "REST: heartbeat (5s)" .-> Reg
    S1 -. "REST: heartbeat (5s)" .-> Reg
    S2 -. "REST: heartbeat (5s)" .-> Reg

    Reg == "Event Notification (REST retry):\nPOST /replication/node-down" ==> Rep
    Rep -- "REST: GET /internal/nodes/:id/chunks\nPUT /chunks/:id/replicas" --> Meta
    Rep -- "REST: GET /nodes?status=UP" --> Reg
    Rep -- "REST: copy chunk (GET -> PUT)" --> S1
    Rep -- "REST: copy chunk (GET -> PUT)" --> S2

    Prom -. "scrape /metrics (5s)" .-> Auth
    Prom -. "scrape /metrics (5s)" .-> Meta
    Prom -. "scrape /metrics (5s)" .-> Reg
    Prom -. "scrape /metrics (5s)" .-> Rep
    Prom -. "scrape /metrics (5s)" .-> S0
    Prom -. "scrape /metrics (5s)" .-> S1
    Prom -. "scrape /metrics (5s)" .-> S2
    Graf --> Prom
```

---

## 2. Collaboration Diagram (File Upload with Replication)

```mermaid
flowchart TB
    C["Client"]
    A["Auth Service"]
    M["Metadata Service"]
    R["Replication Service"]
    N["Node Registry"]
    S0["storage-0"]
    S2["storage-2"]

    C -- "1: POST /files (Bearer JWT, 3 MB file)" --> M
    M -- "2: GET /auth/verify" --> A
    A -- "3: 200 {user_id, role}" --> M
    M -- "4: Split into 1 MB chunks, SHA-256 hash,\ninsert files(UPLOADING) & chunks" --> M
    M -- "5: POST /replication/plan {chunk_id, size}" --> R
    R -- "6: GET /nodes?status=UP" --> N
    N -- "7: [storage-0, storage-1, storage-2]" --> R
    R -- "8: {target_nodes: [storage-0, storage-2]}" --> M
    M -- "9: PUT /objects/c-1 (X-Chunk-SHA256)" --> S0
    M -- "10: PUT /objects/c-1 (X-Chunk-SHA256)" --> S2
    S0 -- "11: 201 Created" --> M
    S2 -- "12: 201 Created" --> M
    M -- "13: Insert chunk_locations,\nmark AVAILABLE when all chunks have 2 copies" --> M
    M -- "14: 201 {file_id, chunks, replication_factor: 2, status: AVAILABLE}" --> C
```

---

## 3. Kubernetes Deployment Diagram (Minikube)

```mermaid
flowchart TB
    subgraph K8s["Kubernetes Namespace: cse474-dfs"]
        subgraph Apps["Stateless Deployments (replicas = 2 each)"]
            AuthPod["Deployment: auth\n2 pods | ClusterIP :8001\n/health & /ready"]
            MetaPod["Deployment: metadata\n2 pods | ClusterIP :8002\n/health & /ready"]
            RegPod["Deployment: node-registry\n2 pods | ClusterIP :8003\n/health & /ready"]
            RepPod["Deployment: replication\n2 pods | ClusterIP :8004\n/health & /ready"]
        end

        subgraph Storage["StatefulSet: storage (replicas = 3)"]
            S0["storage-0\nPVC 512Mi + SQLite"]
            S1["storage-1\nPVC 512Mi + SQLite"]
            S2["storage-2\nPVC 512Mi + SQLite"]
            Headless["Headless Service:\nstorage-headless (clusterIP: None)"]
            ClusterIP["ClusterIP Service:\nstorage :8005"]
        end

        subgraph DB["StatefulSet: postgres (replicas = 1)"]
            PG["postgres:16-alpine\nPVC 1Gi\n4 isolated DBs + 4 users"]
        end

        subgraph Config["Config & Secrets"]
            CM["ConfigMaps\n(URLs, timeouts, chunk size)"]
            SEC["Secrets (git-ignored)\n(DB URLs, JWT, service token)"]
        end

        subgraph Monitoring["Observability Deployments"]
            Prom["Prometheus :9090"]
            Graf["Grafana :3000"]
        end
    end

    AuthPod --> PG
    MetaPod --> PG
    RegPod --> PG
    RepPod --> PG
    Headless --- S0
    Headless --- S1
    Headless --- S2
    ClusterIP --- S0
    ClusterIP --- S1
    ClusterIP --- S2
    CM -.-> Apps
    SEC -.-> Apps
    CM -.-> Storage
    SEC -.-> Storage
    Graf --> Prom
    Prom -.-> Apps
    Prom -.-> Storage
```
