"""Replication Service FastAPI application (T5: planning)."""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from datetime import UTC
from typing import Any

import httpx
from fastapi import FastAPI, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.common import AppError, create_service_app, get_request_id, success_response
from app.config import Settings, load_settings
from app.db import (
    ReplicationPolicy,
    ReplicationTask,
    check_db_health,
    create_db_engine,
    init_db,
    make_session_factory,
)


class PlanRequest(BaseModel):
    chunk_id: int | str
    size: int = Field(ge=0)
    exclude_nodes: list[str] = Field(default_factory=list)
    factor: int | None = Field(default=None, ge=1, le=10)


def _require_service_token(cfg: Settings, provided: str | None) -> None:
    if not cfg.internal_service_token:
        return
    if not provided or not hmac.compare_digest(provided, cfg.internal_service_token):
        raise AppError("UNAUTHORIZED_SERVICE", "Invalid or missing service token.", status_code=401)


def _service_headers(cfg: Settings) -> dict[str, str]:
    headers: dict[str, str] = {}
    if cfg.internal_service_token:
        headers["X-Service-Token"] = cfg.internal_service_token
    return headers


def _fetch_up_nodes(cfg: Settings) -> list[dict[str, Any]]:
    url = f"{cfg.node_registry_url.rstrip('/')}/nodes"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(url, params={"status": "UP"}, headers=_service_headers(cfg))
    except httpx.HTTPError as exc:
        raise AppError(
            "NODE_REGISTRY_UNAVAILABLE",
            f"Failed to contact Node Registry: {exc}",
            status_code=503,
        ) from None
    if resp.status_code != 200:
        raise AppError(
            "NODE_REGISTRY_ERROR",
            f"Node Registry returned HTTP {resp.status_code}.",
            status_code=503,
        )
    payload = resp.json()
    return list(payload.get("data", {}).get("nodes", []))


def _get_default_factor(session_factory: Any, fallback: int) -> int:
    with session_factory() as db:
        policy = db.execute(
            select(ReplicationPolicy).where(ReplicationPolicy.id == 1)
        ).scalar_one_or_none()
        return int(policy.default_factor) if policy is not None else fallback


def _select_target_nodes(
    up_nodes: list[dict[str, Any]],
    factor: int,
    exclude_nodes: set[str],
) -> list[dict[str, Any]]:
    seen_names: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for node in up_nodes:
        name = str(node.get("name", ""))
        if not name or name in exclude_nodes or name in seen_names:
            continue
        seen_names.add(name)
        candidates.append(node)
    # Balance placement by lowest used_bytes, tie-break deterministically by node name.
    candidates.sort(key=lambda n: (int(n.get("used_bytes", 0)), str(n.get("name", ""))))
    return candidates[:factor]


def _serialize_task(task: ReplicationTask) -> dict[str, Any]:
    created = task.created_at
    updated = task.updated_at
    if created and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if updated and updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return {
        "id": task.id,
        "chunk_id": task.chunk_id,
        "source_node": task.source_node,
        "target_node": task.target_node,
        "status": task.status,
        "attempts": int(task.attempts),
        "last_error": task.last_error,
        "created_at": created.isoformat() if created else None,
        "updated_at": updated.isoformat() if updated else None,
    }


def create_app(
    settings: Settings | None = None,
    fetch_up_nodes_fn: Any | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    engine = create_db_engine(cfg.database_url)
    session_factory = make_session_factory(engine)
    up_nodes_provider = fetch_up_nodes_fn or (lambda: _fetch_up_nodes(cfg))

    app = create_service_app(
        service_name=cfg.service_name,
        version=cfg.version,
        log_level=cfg.log_level,
        readiness_checks={"database": lambda: check_db_health(engine)},
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory

    def _custom_metrics() -> list[str]:
        counts = {"PENDING": 0, "IN_PROGRESS": 0, "COMPLETED": 0, "FAILED": 0}
        try:
            with session_factory() as db:
                rows = db.execute(
                    select(ReplicationTask.status, func.count()).group_by(ReplicationTask.status)
                ).all()
                for st, cnt in rows:
                    counts[str(st)] = int(cnt)
        except Exception:
            pass
        lines = [
            "# HELP replication_tasks_total Number of replication tasks by status.",
            "# TYPE replication_tasks_total gauge",
        ]
        for st, cnt in counts.items():
            lines.append(
                f'replication_tasks_total{{service="{cfg.service_name}",status="{st}"}} {cnt}'
            )
        return lines

    app.state.metrics.add_provider(_custom_metrics)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(engine, default_factor=cfg.default_replication_factor)
        yield
        engine.dispose()

    app.router.lifespan_context = lifespan

    @app.post("/replication/plan", tags=["replication"])
    def plan_replication(
        payload: PlanRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        factor = payload.factor or _get_default_factor(
            session_factory, cfg.default_replication_factor
        )
        up_nodes = up_nodes_provider()
        chosen = _select_target_nodes(
            up_nodes=up_nodes,
            factor=factor,
            exclude_nodes={n.strip() for n in payload.exclude_nodes if n.strip()},
        )
        if len(chosen) < factor:
            raise AppError(
                "INSUFFICIENT_STORAGE_NODES",
                f"Need {factor} distinct UP storage nodes, found {len(chosen)}.",
                status_code=503,
                details={"required": factor, "available": len(chosen)},
            )
        target_nodes = [str(n["name"]) for n in chosen]
        target_urls = {str(n["name"]): str(n["base_url"]) for n in chosen}
        return success_response(
            cfg.service_name,
            {
                "chunk_id": payload.chunk_id,
                "target_nodes": target_nodes,
                "target_urls": target_urls,
            },
            get_request_id(request),
            status_code=200,
        )

    @app.get("/replication/tasks", tags=["replication"])
    def list_tasks(
        request: Request,
        status: str | None = Query(default=None),
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        stmt = select(ReplicationTask).order_by(ReplicationTask.id.desc()).limit(200)
        if status is not None:
            normalized = status.strip().upper()
            if normalized not in ("PENDING", "IN_PROGRESS", "COMPLETED", "FAILED"):
                raise AppError("INVALID_STATUS", "Invalid task status filter.", status_code=422)
            stmt = stmt.where(ReplicationTask.status == normalized)

        with session_factory() as db:
            tasks = [_serialize_task(t) for t in db.execute(stmt).scalars().all()]

        return success_response(
            cfg.service_name,
            {"tasks": tasks, "count": len(tasks)},
            get_request_id(request),
            status_code=200,
        )

    return app


app = create_app()
