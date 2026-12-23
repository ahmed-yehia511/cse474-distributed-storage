# API Documentation

Every service follows the standard JSON envelope from Spec §3 (except `GET /metrics`, which uses Prometheus text exposition format, and binary object/file download streams):

**Success envelope:**
```json
{
  "success": true,
  "data": {},
  "meta": { "service": "service-name", "request_id": "uuid" }
}
```

**Error envelope:**
```json
{
  "success": false,
  "error": { "code": "ERROR_CODE", "message": "Description", "details": {} },
  "meta": { "service": "service-name", "request_id": "uuid" }
}
```

**Authentication:**
- User endpoints on Metadata require `Authorization: Bearer <jwt>` (verified via `Auth GET /auth/verify`).
- Internal endpoints require `X-Service-Token: <INTERNAL_SERVICE_TOKEN>`.
- System endpoints on every service: `GET /health`, `GET /ready`, `GET /metrics` (also interactive OpenAPI docs at `/docs`).

---

## 1. Auth Service (`:8001`)

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/auth/register` | Public | Register user (`name`, `email`, `password` >= 8 chars). Returns `201` with `user_id`, `token`, `refresh_token`, `role`, `expires_in`. |
| `POST` | `/auth/login` | Public | Verify bcrypt password hash. Returns `200` with JWT + refresh token. |
| `POST` | `/auth/refresh` | Public | Atomically rotate refresh token (`token_hash` lookup + `FOR UPDATE` on Postgres). |
| `GET` | `/auth/verify` | Bearer JWT | Verify JWT signature & expiry. Returns `{valid, user_id, email, role}`. |

## 2. Metadata Service (`:8002`)

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/files` | Bearer JWT | Multipart file upload (`file`). Splits into 1 MB chunks, SHA-256 hashes each, requests plan from Replication, uploads to 2 distinct nodes, marks `AVAILABLE` only when every chunk has 2 copies. |
| `GET` | `/files` | Bearer JWT | List only the caller's own files. |
| `GET` | `/files/{id}` | Bearer JWT | File metadata + ordered chunks + replica `node_id` list (owner/admin only). |
| `GET` | `/files/{id}/download` | Bearer JWT | Streams reassembled bytes; falls back across replicas on error or SHA-256 mismatch. Sets `X-File-SHA256`. |
| `DELETE` | `/files/{id}` | Bearer JWT | Deletes file record (cascades chunks & locations) and best-effort deletes objects from Storage Nodes. |
| `GET` | `/chunks/{id}/replicas` | Service Token | Return chunk hash, size, and replica nodes. |
| `PUT` | `/chunks/{id}/replicas` | Service Token | Atomically update replicas (`node_ids` replace, or `add_nodes` / `remove_nodes`). |
| `GET` | `/internal/nodes/{node_id}/chunks` | Service Token | List all chunks hosted on `node_id` (used by Replication on node-down). |
| `GET` | `/internal/chunks` | Service Token | List all chunks for `AVAILABLE` files (used by Replication integrity check). |

## 3. Storage Node Service (`:8005`)

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `PUT` | `/objects/{chunk_id}` | Service Token | Atomically write raw bytes (`temp` + `fsync` + `os.replace`). Optional `X-Chunk-SHA256` verification. |
| `GET` | `/objects/{chunk_id}` | Service Token | Verify SHA-256 against SQLite record and return raw bytes (`500 CORRUPT_OBJECT` on mismatch). |
| `DELETE` | `/objects/{chunk_id}` | Service Token | Idempotently delete chunk file and SQLite record. |
| `POST` | `/chaos/latency` | Service Token | Set chaos delay in ms (`latency_ms` / `ms` / `value`) for `/objects/*` only. |
| `POST` | `/chaos/error-rate` | Service Token | Set chaos failure probability `0.0..1.0` (`error_rate` / `rate` / `value`) for `/objects/*` only. |
| `DELETE` | `/chaos` | Service Token | Clear all chaos rules. |

## 4. Node Registry Service (`:8003`)

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/nodes/register` | Service Token | Idempotent upsert of node (`name`, `base_url`, `used_bytes`), marks `UP`. |
| `POST` | `/nodes/{id}/heartbeat` | Service Token | Matches numeric `id` or node `name`; refreshes `last_seen`, `used_bytes`, sets `UP`. |
| `GET` | `/nodes?status=UP\|DOWN` | Service Token | List registered nodes, optionally filtered by status. |

## 5. Replication Service (`:8004`)

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/replication/plan` | Service Token | Select `factor` (default 2) distinct `UP` nodes sorted by lowest `used_bytes`. Returns `503` if insufficient nodes. |
| `POST` | `/replication/node-down` | Service Token | Enqueue idempotent recovery tasks for all chunks affected by `node_id`. |
| `GET` | `/replication/tasks?status=...` | Service Token | List persistent replication tasks and attempt counts. |
| `POST` | `/integrity/check` | Service Token | Verify SHA-256 of every replica of every `AVAILABLE` chunk; optionally auto-enqueue repair tasks (`auto_repair=true`). |
