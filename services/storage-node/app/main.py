"""Storage Node Service FastAPI application."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import random
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.common import AppError, create_service_app, get_request_id, success_response
from app.config import Settings, load_settings
from app.db import (
    ChaosRule,
    StoredObject,
    check_storage_health,
    create_sqlite_engine,
    init_db,
    make_session_factory,
)

CHUNK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class LatencyChaosRequest(BaseModel):
    latency_ms: float | None = Field(default=None, ge=0, le=30000)
    ms: float | None = Field(default=None, ge=0, le=30000)
    value: float | None = Field(default=None, ge=0, le=30000)


class ErrorRateChaosRequest(BaseModel):
    error_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    rate: float | None = Field(default=None, ge=0.0, le=1.0)
    value: float | None = Field(default=None, ge=0.0, le=1.0)


def _require_service_token(cfg: Settings, provided: str | None) -> None:
    if not cfg.internal_service_token or not provided or not hmac.compare_digest(
        provided, cfg.internal_service_token
    ):
        raise AppError("UNAUTHORIZED_SERVICE", "Invalid or missing service token.", status_code=401)


def _validate_chunk_id(chunk_id: str) -> str:
    if not CHUNK_ID_RE.match(chunk_id) or ".." in chunk_id:
        raise AppError("INVALID_CHUNK_ID", "Invalid chunk_id format.", status_code=400)
    return chunk_id


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _get_chaos_state(session_factory: Any) -> tuple[float, float]:
    latency_ms = 0.0
    error_rate = 0.0
    with session_factory() as db:
        rules = list(db.execute(select(ChaosRule).where(ChaosRule.enabled.is_(True))).scalars())
        for rule in rules:
            if rule.type == "latency":
                latency_ms = float(rule.value)
            elif rule.type == "error_rate":
                error_rate = float(rule.value)
    return latency_ms, error_rate


def _get_usage(session_factory: Any) -> tuple[int, int]:
    with session_factory() as db:
        row = db.execute(
            select(
                func.count(StoredObject.chunk_id),
                func.coalesce(func.sum(StoredObject.size), 0),
            )
        ).one()
        return int(row[0]), int(row[1])


def _upsert_chaos(session_factory: Any, rule_type: str, value: float, enabled: bool) -> None:
    with session_factory() as db:
        rule = db.execute(select(ChaosRule).where(ChaosRule.type == rule_type)).scalar_one_or_none()
        if rule is None:
            rule = ChaosRule(type=rule_type, value=value, enabled=enabled)
            db.add(rule)
        else:
            rule.value = value
            rule.enabled = enabled
        db.commit()


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    objects_dir = Path(cfg.data_dir).resolve() / "objects"
    objects_dir.mkdir(parents=True, exist_ok=True)
    engine = create_sqlite_engine(cfg.resolved_sqlite_path)
    session_factory = make_session_factory(engine)

    app = create_service_app(
        service_name=cfg.service_name,
        version=cfg.version,
        log_level=cfg.log_level,
        readiness_checks={"storage": lambda: check_storage_health(engine, objects_dir)},
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.objects_dir = objects_dir

    def _custom_metrics() -> list[str]:
        obj_count = 0
        used_bytes = 0
        latency_ms = 0.0
        error_rate = 0.0
        try:
            obj_count, used_bytes = _get_usage(session_factory)
            latency_ms, error_rate = _get_chaos_state(session_factory)
        except Exception:
            pass
        node = cfg.node_name
        return [
            "# HELP storage_node_used_bytes Total chunk bytes stored on this node.",
            "# TYPE storage_node_used_bytes gauge",
            f'storage_node_used_bytes{{node="{node}",service="{cfg.service_name}"}} {used_bytes}',
            "# HELP storage_node_objects_total Total number of chunks stored on this node.",
            "# TYPE storage_node_objects_total gauge",
            f'storage_node_objects_total{{node="{node}",service="{cfg.service_name}"}} {obj_count}',
            "# HELP storage_node_chaos_latency_ms Configured chaos latency in ms.",
            "# TYPE storage_node_chaos_latency_ms gauge",
            f'storage_node_chaos_latency_ms{{node="{node}",service="{cfg.service_name}"}} '
            f"{latency_ms}",
            "# HELP storage_node_chaos_error_rate Configured chaos error rate (0-1).",
            "# TYPE storage_node_chaos_error_rate gauge",
            f'storage_node_chaos_error_rate{{node="{node}",service="{cfg.service_name}"}} '
            f"{error_rate}",
        ]

    app.state.metrics.add_provider(_custom_metrics)

    async def _maybe_inject_chaos() -> None:
        """Apply chaos rules ONLY when explicitly invoked by /objects/* endpoints."""
        latency_ms, error_rate = _get_chaos_state(session_factory)
        if latency_ms > 0:
            await asyncio.sleep(latency_ms / 1000.0)
        if error_rate > 0 and random.random() < error_rate:
            raise AppError(
                "CHAOS_INJECTED_ERROR",
                "Simulated storage node failure (chaos engineering).",
                status_code=503,
                details={"node": cfg.node_name, "error_rate": error_rate},
            )

    def _headers() -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if cfg.internal_service_token:
            headers["X-Service-Token"] = cfg.internal_service_token
        return headers

    def _register_once() -> bool:
        _, used_bytes = _get_usage(session_factory)
        url = f"{cfg.node_registry_url.rstrip('/')}/nodes/register"
        try:
            with httpx.Client(timeout=cfg.registry_timeout_seconds) as client:
                resp = client.post(
                    url,
                    json={
                        "name": cfg.node_name,
                        "base_url": cfg.node_base_url,
                        "used_bytes": used_bytes,
                    },
                    headers=_headers(),
                )
                return 200 <= resp.status_code < 300
        except httpx.HTTPError:
            return False

    def _heartbeat_once() -> bool:
        _, used_bytes = _get_usage(session_factory)
        url = f"{cfg.node_registry_url.rstrip('/')}/nodes/{cfg.node_name}/heartbeat"
        try:
            with httpx.Client(timeout=cfg.registry_timeout_seconds) as client:
                resp = client.post(
                    url,
                    json={"used_bytes": used_bytes, "base_url": cfg.node_base_url},
                    headers=_headers(),
                )
                if resp.status_code == 404:
                    return _register_once()
                return 200 <= resp.status_code < 300
        except httpx.HTTPError:
            return False

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.internal_service_token or not cfg.internal_service_token.strip():
            raise RuntimeError("INTERNAL_SERVICE_TOKEN must be set and non-empty.")
        init_db(engine)
        stop_event = asyncio.Event()
        task: asyncio.Task[None] | None = None

        async def _registry_loop() -> None:
            registered = False
            while not stop_event.is_set():
                if not registered:
                    registered = await asyncio.to_thread(_register_once)
                    if not registered:
                        app.state.logger.warning(
                            "Failed to register with Node Registry; retrying",
                            extra={"event": "registry_register_retry"},
                        )
                else:
                    ok = await asyncio.to_thread(_heartbeat_once)
                    if not ok:
                        app.state.logger.warning(
                            "Heartbeat failed; will retry",
                            extra={"event": "heartbeat_failed"},
                        )
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=cfg.heartbeat_interval_seconds if registered else 1.5,
                    )
                except TimeoutError:
                    pass

        if cfg.enable_registry_sync:
            task = asyncio.create_task(_registry_loop())
        try:
            yield
        finally:
            stop_event.set()
            if task is not None:
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except TimeoutError:
                    task.cancel()
            engine.dispose()

    app.router.lifespan_context = lifespan

    @app.put("/objects/{chunk_id}", tags=["objects"])
    async def put_object(
        chunk_id: str,
        request: Request,
        x_service_token: str | None = Header(default=None),
        x_chunk_sha256: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        _validate_chunk_id(chunk_id)
        await _maybe_inject_chaos()

        body = await request.body()
        digest = _sha256_hex(body)
        if x_chunk_sha256 and x_chunk_sha256.strip().lower() != digest:
            raise AppError(
                "HASH_MISMATCH",
                "Uploaded chunk SHA-256 does not match X-Chunk-SHA256 header.",
                status_code=400,
                details={"expected": x_chunk_sha256.strip().lower(), "actual": digest},
            )

        target_path = (objects_dir / chunk_id).resolve()
        if target_path.parent != objects_dir:
            raise AppError("INVALID_CHUNK_ID", "Invalid chunk storage path.", status_code=400)

        fd, tmp_name = tempfile.mkstemp(dir=objects_dir, prefix=f".tmp-{chunk_id}-")
        try:
            with os.fdopen(fd, "wb") as tmp_file:
                tmp_file.write(body)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, target_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        with session_factory() as db:
            obj = db.execute(
                select(StoredObject).where(StoredObject.chunk_id == chunk_id)
            ).scalar_one_or_none()
            if obj is None:
                obj = StoredObject(
                    chunk_id=chunk_id,
                    path=str(target_path),
                    size=len(body),
                    hash=digest,
                )
                db.add(obj)
            else:
                obj.path = str(target_path)
                obj.size = len(body)
                obj.hash = digest
            db.commit()

        return success_response(
            cfg.service_name,
            {
                "chunk_id": chunk_id,
                "node": cfg.node_name,
                "size": len(body),
                "hash": digest,
            },
            get_request_id(request),
            status_code=201,
        )

    @app.get("/objects/{chunk_id}", tags=["objects"])
    async def get_object(
        chunk_id: str,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        _validate_chunk_id(chunk_id)
        await _maybe_inject_chaos()

        with session_factory() as db:
            obj = db.execute(
                select(StoredObject).where(StoredObject.chunk_id == chunk_id)
            ).scalar_one_or_none()
            if obj is None:
                raise AppError("OBJECT_NOT_FOUND", f"Chunk '{chunk_id}' not found.", 404)
            file_path = Path(obj.path)
            expected_hash = obj.hash

        if not file_path.exists():
            raise AppError(
                "OBJECT_FILE_MISSING",
                f"Chunk '{chunk_id}' metadata exists but file is missing on disk.",
                status_code=500,
            )

        data = file_path.read_bytes()
        actual_hash = _sha256_hex(data)
        if actual_hash != expected_hash:
            raise AppError(
                "CORRUPT_OBJECT",
                f"Chunk '{chunk_id}' failed SHA-256 integrity verification.",
                status_code=500,
                details={"expected": expected_hash, "actual": actual_hash},
            )

        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "X-Chunk-SHA256": actual_hash,
                "X-Storage-Node": cfg.node_name,
                "X-Request-ID": get_request_id(request),
            },
        )

    @app.delete("/objects/{chunk_id}", tags=["objects"])
    async def delete_object(
        chunk_id: str,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        _validate_chunk_id(chunk_id)
        await _maybe_inject_chaos()

        existed = False
        with session_factory() as db:
            obj = db.execute(
                select(StoredObject).where(StoredObject.chunk_id == chunk_id)
            ).scalar_one_or_none()
            if obj is not None:
                existed = True
                file_path = Path(obj.path)
                db.delete(obj)
                db.commit()
                if file_path.exists():
                    file_path.unlink()

        return success_response(
            cfg.service_name,
            {"chunk_id": chunk_id, "node": cfg.node_name, "deleted": existed},
            get_request_id(request),
            status_code=200,
        )

    @app.post("/chaos/latency", tags=["chaos"])
    def set_latency_chaos(
        payload: LatencyChaosRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        latency = next(
            (v for v in (payload.latency_ms, payload.ms, payload.value) if v is not None),
            None,
        )
        if latency is None:
            raise AppError(
                "INVALID_CHAOS_VALUE",
                "Provide latency_ms (or ms / value).",
                status_code=422,
            )
        _upsert_chaos(session_factory, "latency", float(latency), enabled=latency > 0)
        return success_response(
            cfg.service_name,
            {
                "node": cfg.node_name,
                "type": "latency",
                "latency_ms": float(latency),
                "enabled": latency > 0,
            },
            get_request_id(request),
        )

    @app.post("/chaos/error-rate", tags=["chaos"])
    def set_error_rate_chaos(
        payload: ErrorRateChaosRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        rate = next(
            (v for v in (payload.error_rate, payload.rate, payload.value) if v is not None),
            None,
        )
        if rate is None:
            raise AppError(
                "INVALID_CHAOS_VALUE",
                "Provide error_rate (or rate / value).",
                status_code=422,
            )
        _upsert_chaos(session_factory, "error_rate", float(rate), enabled=rate > 0)
        return success_response(
            cfg.service_name,
            {
                "node": cfg.node_name,
                "type": "error_rate",
                "error_rate": float(rate),
                "enabled": rate > 0,
            },
            get_request_id(request),
        )

    @app.delete("/chaos", tags=["chaos"])
    def clear_chaos(
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        with session_factory() as db:
            for rule in db.execute(select(ChaosRule)).scalars().all():
                rule.enabled = False
                rule.value = 0.0
            db.commit()
        return success_response(
            cfg.service_name,
            {"node": cfg.node_name, "chaos_cleared": True},
            get_request_id(request),
        )

    return app


app = create_app()
