"""Node Registry Service FastAPI application with failure detector."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.common import AppError, create_service_app, get_request_id, success_response
from app.config import Settings, load_settings
from app.db import (
    StorageNodeRecord,
    check_db_health,
    create_db_engine,
    init_db,
    make_session_factory,
)

NotifierFn = Callable[[str, str], bool]


class RegisterNodeRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=512)
    used_bytes: int = Field(default=0, ge=0)


class HeartbeatRequest(BaseModel):
    used_bytes: int | None = Field(default=None, ge=0)
    base_url: str | None = Field(default=None, min_length=1, max_length=512)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _serialize_node(node: StorageNodeRecord) -> dict[str, Any]:
    last_seen = _as_utc(node.last_seen)
    notified_at = _as_utc(node.notified_at)
    return {
        "id": node.id,
        "name": node.name,
        "base_url": node.base_url,
        "last_seen": last_seen.isoformat() if last_seen else None,
        "status": node.status,
        "used_bytes": int(node.used_bytes),
        "notification_pending": bool(node.notification_pending),
        "notified_at": notified_at.isoformat() if notified_at else None,
    }


def _require_service_token(cfg: Settings, provided_token: str | None) -> None:
    if not cfg.internal_service_token or not provided_token or not hmac.compare_digest(
        provided_token, cfg.internal_service_token
    ):
        raise AppError("UNAUTHORIZED_SERVICE", "Invalid or missing service token.", status_code=401)


def _default_notify_replication(cfg: Settings, node_name: str, base_url: str) -> bool:
    url = f"{cfg.replication_service_url.rstrip('/')}/replication/node-down"
    headers = {"Content-Type": "application/json"}
    if cfg.internal_service_token:
        headers["X-Service-Token"] = cfg.internal_service_token
    try:
        with httpx.Client(timeout=cfg.notify_timeout_seconds) as client:
            resp = client.post(
                url,
                json={"node_id": node_name, "base_url": base_url},
                headers=headers,
            )
            return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False


def run_failure_detection_cycle(
    *,
    engine: Any,
    session_factory: Any,
    cfg: Settings,
    notifier: NotifierFn,
    logger: Any,
    now: datetime | None = None,
) -> dict[str, list[str]]:
    """Mark stale UP nodes DOWN and notify Replication (retrying failed notifications)."""
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=cfg.node_down_timeout_seconds)
    newly_down: list[str] = []
    notified: list[str] = []
    failed: list[str] = []

    # Step 1: Detect stale UP nodes atomically (safe under 2 replicas via SKIP LOCKED).
    with session_factory() as db:
        stmt = select(StorageNodeRecord).where(
            StorageNodeRecord.status == "UP",
            StorageNodeRecord.last_seen < cutoff,
        )
        if engine.dialect.name != "sqlite":
            stmt = stmt.with_for_update(skip_locked=True)
        stale_nodes = list(db.execute(stmt).scalars().all())
        for node in stale_nodes:
            node.status = "DOWN"
            node.notification_pending = True
            newly_down.append(node.name)
            logger.warning(
                "Storage node missed heartbeat deadline; marked DOWN",
                extra={
                    "event": "node_marked_down",
                    "details": {"node": node.name, "base_url": node.base_url},
                },
            )
        db.commit()

    # Step 2: Claim pending notifications and call Replication outside the DB transaction.
    pending_items: list[tuple[int, str, str]] = []
    with session_factory() as db:
        stmt = select(StorageNodeRecord).where(
            StorageNodeRecord.status == "DOWN",
            StorageNodeRecord.notification_pending.is_(True),
        )
        if engine.dialect.name != "sqlite":
            stmt = stmt.with_for_update(skip_locked=True)
        for node in db.execute(stmt).scalars().all():
            pending_items.append((node.id, node.name, node.base_url))

    for node_id, node_name, base_url in pending_items:
        ok = False
        try:
            ok = notifier(node_name, base_url)
        except Exception:
            ok = False

        with session_factory() as db:
            node = db.execute(
                select(StorageNodeRecord).where(StorageNodeRecord.id == node_id)
            ).scalar_one_or_none()
            if node is None or node.status != "DOWN":
                continue
            if ok:
                node.notification_pending = False
                node.notified_at = current
                notified.append(node_name)
                logger.info(
                    "Notified Replication Service of node DOWN",
                    extra={"event": "node_down_notified", "details": {"node": node_name}},
                )
            else:
                node.notification_pending = True
                failed.append(node_name)
                logger.error(
                    "Failed to notify Replication Service of node DOWN; will retry",
                    extra={"event": "node_down_notify_failed", "details": {"node": node_name}},
                )
            db.commit()

    return {"marked_down": newly_down, "notified": notified, "failed_notifications": failed}


def create_app(
    settings: Settings | None = None,
    notifier: NotifierFn | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    engine = create_db_engine(cfg.database_url)
    session_factory = make_session_factory(engine)
    notify_fn: NotifierFn = notifier or (
        lambda name, url: _default_notify_replication(cfg, name, url)
    )

    app = create_service_app(
        service_name=cfg.service_name,
        version=cfg.version,
        log_level=cfg.log_level,
        readiness_checks={"database": lambda: check_db_health(engine)},
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.notifier = notify_fn

    def _custom_metrics() -> list[str]:
        up_count = 0
        down_count = 0
        try:
            with session_factory() as db:
                rows = db.execute(
                    select(StorageNodeRecord.status, func.count()).group_by(
                        StorageNodeRecord.status
                    )
                ).all()
                for status, cnt in rows:
                    if status == "UP":
                        up_count = int(cnt)
                    elif status == "DOWN":
                        down_count = int(cnt)
        except Exception:
            pass
        return [
            "# HELP storage_nodes_up Number of storage nodes currently UP.",
            "# TYPE storage_nodes_up gauge",
            f'storage_nodes_up{{service="{cfg.service_name}"}} {up_count}',
            "# HELP storage_nodes_down Number of storage nodes currently DOWN.",
            "# TYPE storage_nodes_down gauge",
            f'storage_nodes_down{{service="{cfg.service_name}"}} {down_count}',
        ]

    app.state.metrics.add_provider(_custom_metrics)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.internal_service_token or not cfg.internal_service_token.strip():
            raise RuntimeError("INTERNAL_SERVICE_TOKEN must be set and non-empty.")
        init_db(engine)
        stop_event = asyncio.Event()
        task: asyncio.Task[None] | None = None

        async def _detector_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.to_thread(
                        run_failure_detection_cycle,
                        engine=engine,
                        session_factory=session_factory,
                        cfg=cfg,
                        notifier=notify_fn,
                        logger=app.state.logger,
                    )
                except Exception:
                    app.state.logger.exception("Error in failure detector loop")
                try:
                    await asyncio.wait_for(
                        stop_event.wait(), timeout=cfg.failure_check_interval_seconds
                    )
                except TimeoutError:
                    pass

        if cfg.enable_background_detector:
            task = asyncio.create_task(_detector_loop())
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

    @app.post("/nodes/register", tags=["nodes"])
    def register_node(
        payload: RegisterNodeRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        name = payload.name.strip()
        base_url = payload.base_url.strip().rstrip("/")
        if not name or not base_url:
            raise AppError("INVALID_NODE", "Node name and base_url are required.", status_code=422)

        now = datetime.now(UTC)
        created = False
        with session_factory() as db:
            node = db.execute(
                select(StorageNodeRecord).where(StorageNodeRecord.name == name)
            ).scalar_one_or_none()
            if node is None:
                node = StorageNodeRecord(
                    name=name,
                    base_url=base_url,
                    last_seen=now,
                    status="UP",
                    used_bytes=payload.used_bytes,
                    notification_pending=False,
                )
                db.add(node)
                created = True
            else:
                node.base_url = base_url
                node.last_seen = now
                node.status = "UP"
                node.used_bytes = payload.used_bytes
                node.notification_pending = False
            db.commit()
            db.refresh(node)
            data = _serialize_node(node)

        return success_response(
            cfg.service_name,
            data,
            get_request_id(request),
            status_code=201 if created else 200,
        )

    @app.post("/nodes/{node_id}/heartbeat", tags=["nodes"])
    def heartbeat(
        node_id: str,
        request: Request,
        payload: HeartbeatRequest | None = None,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        now = datetime.now(UTC)
        with session_factory() as db:
            node: StorageNodeRecord | None = None
            if node_id.isdigit():
                node = db.execute(
                    select(StorageNodeRecord).where(StorageNodeRecord.id == int(node_id))
                ).scalar_one_or_none()
            if node is None:
                node = db.execute(
                    select(StorageNodeRecord).where(StorageNodeRecord.name == node_id)
                ).scalar_one_or_none()
            if node is None:
                raise AppError("NODE_NOT_FOUND", f"Node '{node_id}' is not registered.", 404)

            node.last_seen = now
            node.status = "UP"
            node.notification_pending = False
            if payload is not None:
                if payload.used_bytes is not None:
                    node.used_bytes = payload.used_bytes
                if payload.base_url is not None:
                    node.base_url = payload.base_url.strip().rstrip("/")
            db.commit()
            db.refresh(node)
            data = _serialize_node(node)

        return success_response(cfg.service_name, data, get_request_id(request), status_code=200)

    @app.get("/nodes", tags=["nodes"])
    def list_nodes(
        request: Request,
        status: str | None = Query(default=None),
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        stmt = select(StorageNodeRecord).order_by(StorageNodeRecord.name.asc())
        if status is not None:
            normalized = status.strip().upper()
            if normalized not in ("UP", "DOWN"):
                raise AppError("INVALID_STATUS", "status must be UP or DOWN.", status_code=422)
            stmt = stmt.where(StorageNodeRecord.status == normalized)

        with session_factory() as db:
            nodes = [_serialize_node(n) for n in db.execute(stmt).scalars().all()]

        return success_response(
            cfg.service_name,
            {"nodes": nodes, "count": len(nodes)},
            get_request_id(request),
            status_code=200,
        )

    return app


app = create_app()
