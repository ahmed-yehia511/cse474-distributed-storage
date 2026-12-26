"""Metadata Service FastAPI application (T6)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC
from typing import Any

import httpx
from fastapi import FastAPI, File, Header, Request, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app.common import AppError, create_service_app, get_request_id, success_response
from app.config import Settings, load_settings
from app.db import (
    ChunkLocation,
    ChunkRecord,
    FileRecord,
    check_db_health,
    create_db_engine,
    init_db,
    make_session_factory,
)


class UpdateReplicasRequest(BaseModel):
    node_ids: list[str] | None = None
    add_nodes: list[str] = Field(default_factory=list)
    remove_nodes: list[str] = Field(default_factory=list)


def _chunk_object_key(chunk_id: int) -> str:
    return f"c-{chunk_id}"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_service_token(cfg: Settings, provided: str | None) -> None:
    if not cfg.internal_service_token or not provided or not hmac.compare_digest(
        provided, cfg.internal_service_token
    ):
        raise AppError("UNAUTHORIZED_SERVICE", "Invalid or missing service token.", status_code=401)


def _service_headers(cfg: Settings, request_id: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if cfg.internal_service_token:
        headers["X-Service-Token"] = cfg.internal_service_token
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def _iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _default_verify_jwt(cfg: Settings, authorization: str | None, request_id: str) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AppError("MISSING_TOKEN", "Authorization Bearer token is required.", status_code=401)
    url = f"{cfg.auth_service_url.rstrip('/')}/auth/verify"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(
                url,
                headers={"Authorization": authorization, "X-Request-ID": request_id},
            )
    except httpx.HTTPError as exc:
        raise AppError("AUTH_UNAVAILABLE", f"Auth service unavailable: {exc}", 503) from None
    if resp.status_code != 200:
        raise AppError("UNAUTHORIZED", "Invalid or expired access token.", status_code=401)
    data = resp.json().get("data", {})
    if not data.get("valid"):
        raise AppError("UNAUTHORIZED", "Invalid access token.", status_code=401)
    return data


def _default_plan_replication(
    cfg: Settings, chunk_id: int, size: int, request_id: str
) -> list[tuple[str, str]]:
    url = f"{cfg.replication_service_url.rstrip('/')}/replication/plan"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.post(
                url,
                json={"chunk_id": chunk_id, "size": size},
                headers=_service_headers(cfg, request_id),
            )
    except httpx.HTTPError as exc:
        raise AppError(
            "REPLICATION_UNAVAILABLE", f"Replication service unavailable: {exc}", 503
        ) from None
    if resp.status_code != 200:
        detail = {}
        try:
            detail = resp.json().get("error", {})
        except Exception:
            pass
        raise AppError(
            "REPLICATION_PLAN_FAILED",
            detail.get("message", f"Replication planner returned HTTP {resp.status_code}."),
            status_code=503,
            details=detail.get("details", {}),
        )
    data = resp.json().get("data", {})
    nodes = list(data.get("target_nodes", []))
    urls = dict(data.get("target_urls", {}))
    result: list[tuple[str, str]] = []
    for name in nodes:
        base_url = urls.get(name)
        if not base_url:
            continue
        result.append((str(name), str(base_url).rstrip("/")))
    return result


def _default_list_up_nodes(cfg: Settings, request_id: str) -> dict[str, str]:
    url = f"{cfg.node_registry_url.rstrip('/')}/nodes"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(
                url,
                params={"status": "UP"},
                headers=_service_headers(cfg, request_id),
            )
    except httpx.HTTPError as exc:
        raise AppError(
            "NODE_REGISTRY_UNAVAILABLE", f"Node Registry unavailable: {exc}", 503
        ) from None
    if resp.status_code != 200:
        raise AppError("NODE_REGISTRY_ERROR", f"Registry HTTP {resp.status_code}.", 503)
    nodes = resp.json().get("data", {}).get("nodes", [])
    return {str(n["name"]): str(n["base_url"]).rstrip("/") for n in nodes if n.get("name")}


def _default_put_object(
    cfg: Settings, base_url: str, key: str, data: bytes, sha256_hex: str, request_id: str
) -> bool:
    headers = _service_headers(cfg, request_id)
    headers["X-Chunk-SHA256"] = sha256_hex
    headers["Content-Type"] = "application/octet-stream"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.put(
                f"{base_url.rstrip('/')}/objects/{key}",
                content=data,
                headers=headers,
            )
            return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False


def _default_get_object(
    cfg: Settings, base_url: str, key: str, request_id: str
) -> bytes | None:
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(
                f"{base_url.rstrip('/')}/objects/{key}",
                headers=_service_headers(cfg, request_id),
            )
            if resp.status_code == 200:
                return resp.content
            return None
    except httpx.HTTPError:
        return None


def _default_delete_object(
    cfg: Settings, base_url: str, key: str, request_id: str
) -> bool:
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.delete(
                f"{base_url.rstrip('/')}/objects/{key}",
                headers=_service_headers(cfg, request_id),
            )
            return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False


def create_app(
    settings: Settings | None = None,
    *,
    verify_jwt_fn: Callable[[str | None, str], dict] | None = None,
    plan_fn: Callable[[int, int, str], list[tuple[str, str]]] | None = None,
    list_up_nodes_fn: Callable[[str], dict[str, str]] | None = None,
    put_object_fn: Callable[[str, str, bytes, str, str], bool] | None = None,
    get_object_fn: Callable[[str, str, str], bytes | None] | None = None,
    delete_object_fn: Callable[[str, str, str], bool] | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    engine = create_db_engine(cfg.database_url)
    session_factory = make_session_factory(engine)

    auth_fn = verify_jwt_fn or (lambda auth, rid: _default_verify_jwt(cfg, auth, rid))
    planner = plan_fn or (lambda cid, size, rid: _default_plan_replication(cfg, cid, size, rid))
    up_nodes = list_up_nodes_fn or (lambda rid: _default_list_up_nodes(cfg, rid))
    put_obj = put_object_fn or (
        lambda url, key, data, h, rid: _default_put_object(cfg, url, key, data, h, rid)
    )
    get_obj = get_object_fn or (lambda url, key, rid: _default_get_object(cfg, url, key, rid))
    del_obj = delete_object_fn or (lambda url, key, rid: _default_delete_object(cfg, url, key, rid))

    app = create_service_app(
        service_name=cfg.service_name,
        version=cfg.version,
        log_level=cfg.log_level,
        readiness_checks={"database": lambda: check_db_health(engine)},
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.internal_service_token or not cfg.internal_service_token.strip():
            raise RuntimeError("INTERNAL_SERVICE_TOKEN must be set and non-empty.")
        init_db(engine)
        yield
        engine.dispose()

    app.router.lifespan_context = lifespan

    def _authenticate_user(authorization: str | None, request_id: str) -> dict[str, Any]:
        return auth_fn(authorization, request_id)

    def _get_owned_file(db: Any, file_id: int, user: dict[str, Any]) -> FileRecord:
        record = db.execute(select(FileRecord).where(FileRecord.id == file_id)).scalar_one_or_none()
        if record is None:
            raise AppError("FILE_NOT_FOUND", f"File {file_id} not found.", status_code=404)
        if record.owner_id != int(user["user_id"]) and user.get("role") != "admin":
            raise AppError("FILE_NOT_FOUND", f"File {file_id} not found.", status_code=404)
        return record

    def _store_uploaded_file(
        *,
        authorization: str | None,
        raw_bytes: bytes,
        filename: str,
        req_id: str,
    ) -> dict[str, Any]:
        user = _authenticate_user(authorization, req_id)
        total_size = len(raw_bytes)
        if total_size == 0:
            raise AppError("EMPTY_FILE", "Cannot upload an empty file.", status_code=400)
        if total_size > cfg.max_upload_bytes:
            raise AppError(
                "FILE_TOO_LARGE",
                f"File exceeds max allowed size ({cfg.max_upload_bytes} bytes).",
                status_code=413,
            )

        clean_name = (filename or "upload.bin").strip() or "upload.bin"
        chunk_size = cfg.chunk_size_bytes
        slices = [raw_bytes[i : i + chunk_size] for i in range(0, total_size, chunk_size)]

        with session_factory() as db:
            file_rec = FileRecord(
                owner_id=int(user["user_id"]),
                filename=clean_name[:255],
                size=total_size,
                status="UPLOADING",
            )
            db.add(file_rec)
            db.commit()
            db.refresh(file_rec)
            file_id = int(file_rec.id)

        written_objects: list[tuple[str, str]] = []  # (base_url, object_key)
        try:
            for idx, chunk_bytes in enumerate(slices):
                digest = _sha256_hex(chunk_bytes)
                with session_factory() as db:
                    chunk_rec = ChunkRecord(
                        file_id=file_id,
                        chunk_no=idx,
                        hash=digest,
                        size=len(chunk_bytes),
                    )
                    db.add(chunk_rec)
                    db.commit()
                    db.refresh(chunk_rec)
                    chunk_id = int(chunk_rec.id)

                key = _chunk_object_key(chunk_id)
                targets = planner(chunk_id, len(chunk_bytes), req_id)
                if len(targets) < cfg.replication_factor:
                    raise AppError(
                        "INSUFFICIENT_REPLICAS",
                        f"Expected {cfg.replication_factor} target nodes, got {len(targets)}.",
                        status_code=503,
                    )

                placed_nodes: list[str] = []
                for node_name, base_url in targets:
                    if node_name in placed_nodes:
                        continue
                    ok = put_obj(base_url, key, chunk_bytes, digest, req_id)
                    if ok:
                        placed_nodes.append(node_name)
                        written_objects.append((base_url, key))

                if len(placed_nodes) < cfg.replication_factor:
                    raise AppError(
                        "REPLICATION_WRITE_FAILED",
                        f"Chunk {chunk_id} replicated to {len(placed_nodes)}/"
                        f"{cfg.replication_factor} nodes.",
                        status_code=503,
                        details={"chunk_id": chunk_id, "placed_nodes": placed_nodes},
                    )

                with session_factory() as db:
                    for node_name in placed_nodes:
                        db.add(ChunkLocation(chunk_id=chunk_id, node_id=node_name))
                    db.commit()
        except Exception:
            # Mark FAILED and best-effort cleanup written chunk objects.
            for base_url, key in written_objects:
                del_obj(base_url, key, req_id)
            with session_factory() as db:
                rec = db.execute(
                    select(FileRecord).where(FileRecord.id == file_id)
                ).scalar_one_or_none()
                if rec is not None:
                    rec.status = "FAILED"
                    db.commit()
            raise

        with session_factory() as db:
            rec = db.execute(select(FileRecord).where(FileRecord.id == file_id)).scalar_one()
            rec.status = "AVAILABLE"
            db.commit()

        return {
            "file_id": file_id,
            "filename": clean_name,
            "size": total_size,
            "chunks": len(slices),
            "replication_factor": cfg.replication_factor,
            "status": "AVAILABLE",
        }

    @app.post("/files", tags=["files"])
    async def upload_file(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008
        authorization: str | None = Header(default=None),
    ):
        req_id = get_request_id(request)
        raw_bytes = await file.read()
        result = await asyncio.to_thread(
            _store_uploaded_file,
            authorization=authorization,
            raw_bytes=raw_bytes,
            filename=file.filename or "upload.bin",
            req_id=req_id,
        )
        return success_response(cfg.service_name, result, req_id, status_code=201)

    @app.get("/files", tags=["files"])
    def list_files(
        request: Request,
        authorization: str | None = Header(default=None),
    ):
        req_id = get_request_id(request)
        user = _authenticate_user(authorization, req_id)
        with session_factory() as db:
            records = list(
                db.execute(
                    select(FileRecord)
                    .where(FileRecord.owner_id == int(user["user_id"]))
                    .order_by(FileRecord.id.desc())
                ).scalars()
            )
            items = [
                {
                    "file_id": r.id,
                    "filename": r.filename,
                    "size": int(r.size),
                    "status": r.status,
                    "created_at": _iso(r.created_at),
                }
                for r in records
            ]
        return success_response(
            cfg.service_name, {"files": items, "count": len(items)}, req_id, status_code=200
        )

    @app.get("/files/{file_id}", tags=["files"])
    def get_file_metadata(
        file_id: int,
        request: Request,
        authorization: str | None = Header(default=None),
    ):
        req_id = get_request_id(request)
        user = _authenticate_user(authorization, req_id)
        with session_factory() as db:
            record = _get_owned_file(db, file_id, user)
            chunks = list(
                db.execute(
                    select(ChunkRecord)
                    .where(ChunkRecord.file_id == record.id)
                    .order_by(ChunkRecord.chunk_no.asc())
                ).scalars()
            )
            chunk_ids = [c.id for c in chunks]
            locs: dict[int, list[str]] = {cid: [] for cid in chunk_ids}
            if chunk_ids:
                for loc in db.execute(
                    select(ChunkLocation)
                    .where(ChunkLocation.chunk_id.in_(chunk_ids))
                    .order_by(ChunkLocation.node_id.asc())
                ).scalars():
                    locs[loc.chunk_id].append(loc.node_id)

            data = {
                "file_id": record.id,
                "owner_id": record.owner_id,
                "filename": record.filename,
                "size": int(record.size),
                "status": record.status,
                "created_at": _iso(record.created_at),
                "chunks": [
                    {
                        "chunk_id": c.id,
                        "object_key": _chunk_object_key(c.id),
                        "chunk_no": c.chunk_no,
                        "hash": c.hash,
                        "size": int(c.size),
                        "replicas": locs.get(c.id, []),
                    }
                    for c in chunks
                ],
            }
        return success_response(cfg.service_name, data, req_id, status_code=200)

    @app.get("/files/{file_id}/download", tags=["files"])
    def download_file(
        file_id: int,
        request: Request,
        authorization: str | None = Header(default=None),
    ):
        req_id = get_request_id(request)
        user = _authenticate_user(authorization, req_id)

        with session_factory() as db:
            record = _get_owned_file(db, file_id, user)
            if record.status != "AVAILABLE":
                raise AppError(
                    "FILE_NOT_AVAILABLE",
                    f"File {file_id} is not available (status={record.status}).",
                    status_code=409,
                )
            filename = record.filename
            chunks = list(
                db.execute(
                    select(ChunkRecord)
                    .where(ChunkRecord.file_id == record.id)
                    .order_by(ChunkRecord.chunk_no.asc())
                ).scalars()
            )
            chunk_ids = [c.id for c in chunks]
            locs: dict[int, list[str]] = {cid: [] for cid in chunk_ids}
            if chunk_ids:
                for loc in db.execute(
                    select(ChunkLocation)
                    .where(ChunkLocation.chunk_id.in_(chunk_ids))
                    .order_by(ChunkLocation.node_id.asc())
                ).scalars():
                    locs[loc.chunk_id].append(loc.node_id)

        up_map = up_nodes(req_id)
        output = bytearray()
        for chunk in chunks:
            key = _chunk_object_key(chunk.id)
            candidate_nodes = [n for n in locs.get(chunk.id, []) if n in up_map]
            chunk_bytes: bytes | None = None
            for node_name in candidate_nodes:
                fetched = get_obj(up_map[node_name], key, req_id)
                if fetched is None:
                    continue
                if _sha256_hex(fetched) != chunk.hash:
                    app.state.logger.warning(
                        "Replica returned corrupted chunk; falling back",
                        extra={
                            "event": "chunk_hash_mismatch_fallback",
                            "request_id": req_id,
                            "details": {"chunk_id": chunk.id, "node": node_name},
                        },
                    )
                    continue
                chunk_bytes = fetched
                break
            if chunk_bytes is None:
                raise AppError(
                    "CHUNK_UNAVAILABLE",
                    f"No healthy replica returned valid data for chunk {chunk.id}.",
                    status_code=503,
                )
            output.extend(chunk_bytes)

        assembled = bytes(output)
        safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
        return Response(
            content=assembled,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "X-File-SHA256": _sha256_hex(assembled),
                "X-File-Size": str(len(assembled)),
                "X-Request-ID": req_id,
            },
        )

    @app.delete("/files/{file_id}", tags=["files"])
    def delete_file(
        file_id: int,
        request: Request,
        authorization: str | None = Header(default=None),
    ):
        req_id = get_request_id(request)
        user = _authenticate_user(authorization, req_id)
        with session_factory() as db:
            record = _get_owned_file(db, file_id, user)
            chunks = list(
                db.execute(select(ChunkRecord).where(ChunkRecord.file_id == record.id)).scalars()
            )
            chunk_ids = [c.id for c in chunks]
            targets: list[tuple[str, str]] = []
            if chunk_ids:
                for loc in db.execute(
                    select(ChunkLocation).where(ChunkLocation.chunk_id.in_(chunk_ids))
                ).scalars():
                    targets.append((loc.node_id, _chunk_object_key(loc.chunk_id)))
            db.delete(record)
            db.commit()

        # Best-effort delete chunk objects on UP nodes.
        try:
            up_map = up_nodes(req_id)
            for node_name, key in targets:
                if node_name in up_map:
                    del_obj(up_map[node_name], key, req_id)
        except Exception:
            pass

        return success_response(
            cfg.service_name,
            {"file_id": file_id, "deleted": True},
            req_id,
            status_code=200,
        )

    @app.get("/chunks/{chunk_id}/replicas", tags=["chunks"])
    def get_chunk_replicas(
        chunk_id: int,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        with session_factory() as db:
            chunk = db.execute(
                select(ChunkRecord).where(ChunkRecord.id == chunk_id)
            ).scalar_one_or_none()
            if chunk is None:
                raise AppError("CHUNK_NOT_FOUND", f"Chunk {chunk_id} not found.", status_code=404)
            replicas = list(
                db.execute(
                    select(ChunkLocation.node_id)
                    .where(ChunkLocation.chunk_id == chunk_id)
                    .order_by(ChunkLocation.node_id.asc())
                ).scalars()
            )
        return success_response(
            cfg.service_name,
            {
                "chunk_id": chunk.id,
                "object_key": _chunk_object_key(chunk.id),
                "file_id": chunk.file_id,
                "hash": chunk.hash,
                "size": int(chunk.size),
                "replicas": replicas,
            },
            get_request_id(request),
        )

    @app.put("/chunks/{chunk_id}/replicas", tags=["chunks"])
    def update_chunk_replicas(
        chunk_id: int,
        payload: UpdateReplicasRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        with session_factory() as db:
            chunk = db.execute(
                select(ChunkRecord).where(ChunkRecord.id == chunk_id)
            ).scalar_one_or_none()
            if chunk is None:
                raise AppError("CHUNK_NOT_FOUND", f"Chunk {chunk_id} not found.", status_code=404)

            if payload.node_ids is not None:
                desired = sorted({n.strip() for n in payload.node_ids if n.strip()})
                db.execute(delete(ChunkLocation).where(ChunkLocation.chunk_id == chunk_id))
                db.flush()
                for node_name in desired:
                    db.add(ChunkLocation(chunk_id=chunk_id, node_id=node_name))
            else:
                to_remove = {n.strip() for n in payload.remove_nodes if n.strip()}
                to_add = {n.strip() for n in payload.add_nodes if n.strip()}
                if to_remove:
                    db.execute(
                        delete(ChunkLocation).where(
                            ChunkLocation.chunk_id == chunk_id,
                            ChunkLocation.node_id.in_(to_remove),
                        )
                    )
                existing = set(
                    db.execute(
                        select(ChunkLocation.node_id).where(ChunkLocation.chunk_id == chunk_id)
                    ).scalars()
                )
                for node_name in sorted(to_add - existing):
                    db.add(ChunkLocation(chunk_id=chunk_id, node_id=node_name))
            db.commit()
            replicas = list(
                db.execute(
                    select(ChunkLocation.node_id)
                    .where(ChunkLocation.chunk_id == chunk_id)
                    .order_by(ChunkLocation.node_id.asc())
                ).scalars()
            )
        return success_response(
            cfg.service_name,
            {
                "chunk_id": chunk_id,
                "object_key": _chunk_object_key(chunk_id),
                "replicas": replicas,
            },
            get_request_id(request),
        )

    @app.get("/internal/nodes/{node_id}/chunks", tags=["internal"])
    def list_node_chunks(
        node_id: str,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        with session_factory() as db:
            chunk_ids = list(
                db.execute(
                    select(ChunkLocation.chunk_id).where(ChunkLocation.node_id == node_id)
                ).scalars()
            )
            items: list[dict[str, Any]] = []
            if chunk_ids:
                chunks = list(
                    db.execute(select(ChunkRecord).where(ChunkRecord.id.in_(chunk_ids))).scalars()
                )
                locs_map: dict[int, list[str]] = {cid: [] for cid in chunk_ids}
                for loc in db.execute(
                    select(ChunkLocation)
                    .where(ChunkLocation.chunk_id.in_(chunk_ids))
                    .order_by(ChunkLocation.node_id.asc())
                ).scalars():
                    locs_map[loc.chunk_id].append(loc.node_id)
                for c in chunks:
                    items.append(
                        {
                            "chunk_id": c.id,
                            "object_key": _chunk_object_key(c.id),
                            "file_id": c.file_id,
                            "hash": c.hash,
                            "size": int(c.size),
                            "replicas": locs_map.get(c.id, []),
                        }
                    )
        return success_response(
            cfg.service_name,
            {"node_id": node_id, "chunks": items, "count": len(items)},
            get_request_id(request),
        )

    @app.get("/internal/chunks", tags=["internal"])
    def list_all_chunks(
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        """List all chunks for AVAILABLE files (used by Replication integrity checker)."""
        _require_service_token(cfg, x_service_token)
        with session_factory() as db:
            rows = list(
                db.execute(
                    select(ChunkRecord)
                    .join(FileRecord, ChunkRecord.file_id == FileRecord.id)
                    .where(FileRecord.status == "AVAILABLE")
                    .order_by(ChunkRecord.id.asc())
                ).scalars()
            )
            chunk_ids = [c.id for c in rows]
            locs_map: dict[int, list[str]] = {cid: [] for cid in chunk_ids}
            if chunk_ids:
                for loc in db.execute(
                    select(ChunkLocation)
                    .where(ChunkLocation.chunk_id.in_(chunk_ids))
                    .order_by(ChunkLocation.node_id.asc())
                ).scalars():
                    locs_map[loc.chunk_id].append(loc.node_id)
            items = [
                {
                    "chunk_id": c.id,
                    "object_key": _chunk_object_key(c.id),
                    "file_id": c.file_id,
                    "hash": c.hash,
                    "size": int(c.size),
                    "replicas": locs_map.get(c.id, []),
                }
                for c in rows
            ]
        return success_response(
            cfg.service_name,
            {"chunks": items, "count": len(items)},
            get_request_id(request),
        )

    return app


app = create_app()
