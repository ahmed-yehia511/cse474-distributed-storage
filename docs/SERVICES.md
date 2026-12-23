# Per-Service Design Deliverables (ERDs & Sequence Diagrams)

Each of the 5 microservices owns its database with strict isolation (no cross-service DB access).

---

## 1. Auth Service

### Data Ownership (ERD)
```mermaid
erDiagram
    USERS ||--o{ REFRESH_TOKENS : owns
    USERS {
        int id PK
        string name
        string email UK "UNIQUE, indexed"
        string password_hash "bcrypt"
        string role "CHECK IN ('user','admin')"
        datetime created_at
    }
    REFRESH_TOKENS {
        int id PK
        int user_id FK "ON DELETE CASCADE, indexed"
        string token_hash UK "SHA-256, UNIQUE, indexed"
        datetime expires_at "indexed"
    }
```
**Lifecycle:** Users are created on registration; refresh tokens are rotated atomically on `/auth/refresh` (old deleted, new inserted with `FOR UPDATE` on Postgres) and purged when expired.

### Sequence Diagram
```mermaid
sequenceDiagram
    participant C as Client
    participant A as Auth Service
    participant DB as auth_db
    participant M as Metadata Service

    C->>A: POST /auth/register {name, email, password}
    A->>A: bcrypt hash password + generate opaque refresh token
    A->>DB: INSERT users + refresh_tokens(SHA-256 hash)
    A-->>C: 201 {user_id, token (JWT), refresh_token}

    C->>A: POST /auth/refresh {refresh_token}
    A->>DB: SELECT ... FOR UPDATE by SHA-256 hash
    A->>DB: DELETE old token, INSERT rotated token
    A-->>C: 200 {token, refresh_token}

    C->>M: GET /files (Bearer JWT)
    M->>A: GET /auth/verify (Bearer JWT)
    A-->>M: 200 {valid: true, user_id, email, role}
```

---

## 2. Metadata Service

### Data Ownership (ERD)
```mermaid
erDiagram
    FILES ||--|{ CHUNKS : contains
    CHUNKS ||--|{ CHUNK_LOCATIONS : replicated_on
    FILES {
        int id PK
        int owner_id "indexed"
        string filename
        bigint size "CHECK >= 0"
        string status "UPLOADING | AVAILABLE | FAILED"
        datetime created_at
    }
    CHUNKS {
        int id PK
        int file_id FK "ON DELETE CASCADE, indexed"
        int chunk_no "UNIQUE(file_id, chunk_no)"
        string hash "SHA-256 hex"
        bigint size "CHECK >= 0"
    }
    CHUNK_LOCATIONS {
        int id PK
        int chunk_id FK "ON DELETE CASCADE, indexed"
        string node_id "UNIQUE(chunk_id, node_id), indexed"
    }
```
**Lifecycle:** Files start as `UPLOADING`, transition to `AVAILABLE` only when every chunk has 2 recorded replicas, or `FAILED` (with best-effort cleanup) on write/plan failure. Deleting a file cascades to chunks and locations.

### Sequence Diagram
```mermaid
sequenceDiagram
    participant C as Client
    participant M as Metadata
    participant A as Auth
    participant R as Replication
    participant S as Storage Nodes

    C->>M: POST /files (multipart)
    M->>A: GET /auth/verify
    A-->>M: valid user_id
    M->>M: Split 1MB chunks + SHA-256
    loop Each chunk
        M->>R: POST /replication/plan
        R-->>M: [storage-0, storage-2]
        M->>S: PUT /objects/c-{id} (x2)
        S-->>M: 201 Created
    end
    M->>M: Mark file AVAILABLE
    M-->>C: 201 {file_id, chunks, replication_factor: 2, status: AVAILABLE}
```

---

## 3. Storage Node Service

### Data Ownership (ERD — Local SQLite per Node)
```mermaid
erDiagram
    OBJECTS {
        string chunk_id PK
        string path
        bigint size "CHECK >= 0"
        string hash "SHA-256 hex"
    }
    CHAOS_RULES {
        int id PK
        string type UK "latency | error_rate"
        float value
        bool enabled
    }
```
**Lifecycle:** Objects are written atomically via temp file + `fsync` + `os.replace`, verified on every `GET`, and removed on `DELETE`. Chaos rules persist in SQLite and apply strictly to `/objects/*` (never `/health`, `/ready`, or `/metrics`).

### Sequence Diagram
```mermaid
sequenceDiagram
    participant SN as Storage Node
    participant NR as Node Registry
    participant M as Metadata

    SN->>NR: POST /nodes/register {name, base_url, used_bytes}
    NR-->>SN: 201 UP
    loop Every 5 seconds
        SN->>NR: POST /nodes/{name}/heartbeat {used_bytes}
        NR-->>SN: 200 UP
    end
    M->>SN: PUT /objects/c-1 (X-Chunk-SHA256)
    SN->>SN: Apply chaos (if enabled) + verify SHA-256 + atomic write
    SN-->>M: 201 {chunk_id, size, hash}
    M->>SN: GET /objects/c-1
    SN->>SN: Read file + verify SHA-256
    SN-->>M: 200 bytes (or 500 CORRUPT_OBJECT)
```

---

## 4. Node Registry Service

### Data Ownership (ERD)
```mermaid
erDiagram
    NODES {
        int id PK
        string name UK "UNIQUE, indexed"
        string base_url
        datetime last_seen "indexed with status"
        string status "UP | DOWN"
        bigint used_bytes "CHECK >= 0"
        bool notification_pending
        datetime notified_at "nullable"
    }
```
**Lifecycle:** Nodes register idempotently as `UP`, refresh `last_seen` on heartbeat, flip to `DOWN` with `notification_pending = true` after 15 s silence, and clear `notification_pending` only once Replication confirms `POST /replication/node-down`.

### Sequence Diagram
```mermaid
sequenceDiagram
    participant SN as Storage Node
    participant NR as Node Registry
    participant DB as registry_db
    participant RP as Replication

    SN->>NR: POST /nodes/storage-1/heartbeat
    NR->>DB: UPDATE last_seen=now, status='UP'
    Note over NR: 15s passes with no heartbeat
    NR->>DB: SELECT ... FOR UPDATE SKIP LOCKED (status='UP' AND last_seen < cutoff)
    NR->>DB: UPDATE status='DOWN', notification_pending=true
    NR->>RP: POST /replication/node-down {node_id: 'storage-1'}
    alt Success (2xx)
        NR->>DB: UPDATE notification_pending=false, notified_at=now
    else Failure / Timeout
        Note over NR: Retry automatically on next detector cycle
    end
```

---

## 5. Replication Service

### Data Ownership (ERD)
```mermaid
erDiagram
    REPLICATION_POLICIES {
        int id PK
        int default_factor "default 2, CHECK >= 1"
    }
    REPLICATION_TASKS {
        int id PK
        string chunk_id "indexed"
        string source_node
        string target_node
        string replace_node "nullable"
        string expected_hash "nullable"
        string status "PENDING | IN_PROGRESS | COMPLETED | FAILED"
        int attempts "CHECK >= 0"
        text last_error "nullable"
        datetime created_at
        datetime updated_at
    }
```
**Lifecycle:** Recovery/integrity requests enqueue idempotent `PENDING` tasks. Workers claim rows with `FOR UPDATE SKIP LOCKED` on Postgres, increment `attempts`, copy + SHA-256 verify, update Metadata, and mark `COMPLETED` (or retry up to `TASK_MAX_ATTEMPTS` before marking `FAILED`).

### Sequence Diagram
```mermaid
sequenceDiagram
    participant NR as Node Registry
    participant RP as Replication
    participant M as Metadata
    participant S0 as storage-0 (UP)
    participant S2 as storage-2 (UP)

    NR->>RP: POST /replication/node-down {node_id: 'storage-1'}
    RP->>M: GET /internal/nodes/storage-1/chunks
    M-->>RP: Affected chunks + surviving replicas
    RP->>NR: GET /nodes?status=UP
    NR-->>RP: [storage-0, storage-2]
    RP->>RP: Enqueue idempotent PENDING tasks
    Note over RP: Background worker (SKIP LOCKED)
    RP->>S0: GET /objects/c-1
    S0-->>RP: Chunk bytes
    RP->>RP: Verify SHA-256 == expected_hash
    RP->>S2: PUT /objects/c-1 (X-Chunk-SHA256)
    S2-->>RP: 201 Created
    RP->>M: PUT /chunks/1/replicas {add_nodes: ['storage-2'], remove_nodes: ['storage-1']}
    M-->>RP: 200 OK
    RP->>RP: Mark task COMPLETED
```
